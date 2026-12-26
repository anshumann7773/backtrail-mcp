"""The questions other than why."""

import pytest

from backtrail import questions, text

SHOP = """
class Cart:
    def __init__(self):
        self.items = []
        self.total = 0
    def add(self, price, count):
        if count > 10:
            price = price * 0.9
        self.items.append(price)
        self.total += price * count
    def clear(self):
        self.items = []
cart = Cart()
cart.add(4, 2)
cart.add(3, 1)
for gift in []:
    cart.add(0, 1)
print(cart.total)
"""


def test_why_not_names_the_condition(record):
    answer = questions.why_not(record(main=SHOP), "main.py:8")
    assert not answer.ran
    assert "`if count > 10`" in answer.reason and "ran 2 times and was false every time" in answer.reason
    assert [s.sources[0].value for s in answer.steps] == ["2", "1"]


@pytest.mark.parametrize("line, words", [(12, "Cart.clear was never called"), (17, "nothing to loop over")])
def test_why_not_for_calls_and_loops(record, line, words):
    assert words in questions.why_not(record(main=SHOP), f"main.py:{line}").reason


def test_why_not_after_an_early_return(record):
    recording = record(main="def f(x):\n    for i in x:\n        return i\n    return 2\nf([5])\n")
    assert "the function returned there" in questions.why_not(recording, "main.py:4").reason


def test_why_not_for_a_line_that_ran(record):
    recording = record(main=SHOP)
    assert len(questions.why_not(recording, "main.py:9").ran) == 2
    assert "did run, 2 times" in text.why_not(recording, questions.why_not(recording, "main.py:9"))


@pytest.mark.parametrize("place", ["main.py", "other.py:3", "main.py:999"])
def test_unanswerable_places_say_why(record, place):
    with pytest.raises(questions.Unanswerable):
        questions.why_not(record(main=SHOP), place)


def test_history(record):
    recording = record(main=SHOP)
    assert [c.value for c in questions.history(recording, "self.total")] == ["0", "8", "11"]
    assert [c.value for c in questions.history(recording, "price", where="add")] == ["4", "3"]
    with pytest.raises(questions.Unanswerable):
        questions.history(recording, "nothing")


def test_history_of_a_list(record):
    recording = record(main=SHOP)
    assert [c.value for c in questions.history(recording, "items")] == ["[]", "[4]", "[4, 3]"]


def test_a_file_that_cannot_be_imported(record):
    recording = record(("-m", "pytest", "-q", "main.py"), main="limit = 0\nshare = 10 / limit\ndef test_a(): pass\n")
    assert [s.code for s in questions.why(recording).steps][:1] == ["share = 10 / limit"]


def test_a_failure_in_a_subtest(record):
    code = "import unittest\nclass T(unittest.TestCase):\n    def test_all(self):\n        for n in (1, 2, 3):\n"
    code += "            with self.subTest(n=n):\n                self.assertLess(n, 2)\n"
    answer = questions.why(record(("-m", "unittest", "main"), main=code))
    assert answer.steps[0].code == "self.assertLess(n, 2)"
    assert {s.text: s.value for s in answer.steps[0].sources}["n"] == "2"


def test_find_value(record):
    recording = record(main=SHOP)
    count, steps = questions.find_value(recording, "11")
    assert steps[0].code == "self.total += price * count"
    with pytest.raises(questions.Unanswerable):
        questions.find_value(recording, "12345")


def test_look_shows_the_moment_not_the_end(record):
    recording = record(main=SHOP)
    first = questions.why_not(recording, "main.py:10").ran[0]
    moment = questions.look(recording, first)
    assert {v.text: v.value for v in moment.variables}["price"] == "4"
    assert moment.callers[0].code == "cart.add(4, 2)"


def test_compare(record):
    program = "import sys\nn = int(sys.argv[1])\nif n > 5:\n    print('big')\nprint('end')\n"
    small = record(("main.py", "1"), main=program)
    big = record(("main.py", "9"), main=program)
    again = record(("main.py", "9"), main=program)
    answer = questions.compare(small, big)
    assert answer.path[0].code == "print('end')" and answer.path[1].code == "print('big')"
    assert questions.compare(big, again).path is None


def test_compare_when_one_run_ends_first(record):
    first = record(main="print(1)\n")
    second = record(main="print(1)\nprint(2)\n")
    for one, two in ((first, second), (second, first)):
        assert questions.compare(one, two).path is not None


@pytest.mark.parametrize("runner", [("-m", "pytest", "-q", "main.py"), ("-m", "unittest", "main")])
def test_test_outcomes(record, runner):
    pytest_only = """
import pytest
@pytest.mark.skip
def test_skipped(): assert 0
@pytest.mark.xfail
def test_expected(): assert 0
@pytest.mark.xfail(False, reason="only elsewhere")
def test_not_expected(): assert 0
"""
    code = "import unittest\nclass T(unittest.TestCase):\n    def test_good(self): pass\n    def test_bad(self): self.assertEqual(1, 2)\n"
    if "pytest" in runner:
        pytest.importorskip("pytest")
        code += pytest_only
    recording = record(runner, main=code)
    outcomes = {t["name"].replace("::", ".").rpartition(".")[2]: t["outcome"] for t in recording.tests}
    expected = {"test_good": "passed", "test_bad": "failed"}
    if "pytest" in runner:
        expected |= {"test_skipped": "skipped", "test_expected": "skipped", "test_not_expected": "failed"}
    assert outcomes == expected
