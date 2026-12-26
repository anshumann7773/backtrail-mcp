"""Does the trail lead to the line where a value went wrong?"""

import pytest

from backtrail import questions


def codes(recording, **options):
    return [step.code for step in questions.why(recording, **options).steps]


def origins(recording):
    """The code of every step on the trail and of the plain values shown inside it."""
    steps = questions.why(recording).steps
    return {s.code for s in steps} | {recording.step(x.step).code for s in steps for x in s.sources if x.step}


def test_through_variables_and_arithmetic(record):
    recording = record(main="price = 10\ncount = -2\nunused = 7\ntotal = price * count\nassert total > 0\n")
    assert codes(recording) == ["assert total > 0", "total = price * count"]
    assert "count = -2" in origins(recording) and "unused = 7" not in origins(recording)


def test_the_last_assignment_counts(record):
    recording = record(main="x = 1\nx = 2\nx = 3\nassert x == 2\nx = 4\n")
    assert origins(recording) == {"assert x == 2", "x = 3"}


def test_through_calls_and_arguments(record):
    recording = record(
        main="""
        def half(number):
            return number / 2
        def handed_on(number):
            return half(number)
        start = 5
        assert handed_on(start) == 2
        """
    )
    found = origins(recording)
    assert {"return number / 2", "start = 5"} <= found


def test_through_attributes_and_other_files(record):
    recording = record(
        settings="LIMIT = 3\n",
        main="""
        from settings import LIMIT
        class Box:
            def __init__(self, size):
                self.size = size
        box = Box(LIMIT)
        assert box.size == 4
        """,
    )
    steps = questions.why(recording).steps
    assert "self.size = size" in {s.code for s in steps}
    places = {recording.step(x.step).place for s in steps for x in s.sources if x.step}
    assert "settings.py:1" in places


@pytest.mark.parametrize(
    "change",
    ["items.append(-1)", "items[0] = -1", "items += [-1]", "items.insert(0, -1)", "items.extend([-1])"],
)
def test_changes_in_place(record, change):
    recording = record(main=f"items = [1, 2]\nsame = items\n{change}\nassert min(same) > 0\n")
    assert change in origins(recording)


def test_dicts_and_loops(record):
    recording = record(
        main="""
        stock = {}
        stock["bread"] = 4
        stock["milk"] = -1
        for name, count in stock.items():
            left = count
            assert left >= 0, name
        """
    )
    assert 'stock["milk"] = -1' in origins(recording)


def test_the_condition_that_chose_the_line(record):
    recording = record(
        main="""
        member = False
        if member:
            price = 5
        else:
            price = 9
        assert price == 5
        """
    )
    assert "if member:" in codes(recording)


def test_an_error_that_was_caught_and_raised_again(record):
    recording = record(
        main="""
        def read(text):
            return int(text)
        try:
            value = read("12a")
        except ValueError as error:
            raise RuntimeError("bad input") from error
        """
    )
    assert "return int(text)" in codes(recording)


def test_a_bare_raise(record):
    recording = record(
        main="""
        import json
        def load(text):
            try:
                return json.loads(text)
            except ValueError as error:
                if not text:
                    return None
                raise
        load("{oops")
        """
    )
    assert codes(recording)[:2] == ["raise", "except ValueError as error:"]
    assert "return json.loads(text)" in codes(recording)


def test_python_code_called_by_a_builtin(record):
    recording = record(
        main="""
        class Money:
            def __init__(self, cents):
                self.cents = cents
            def __str__(self):
                return f"{self.cents / 10} euros"
        assert str(Money(250)) == "2.5 euros"
        """
    )
    assert 'return f"{self.cents / 10} euros"' in codes(recording)


def test_the_way_of_the_error(record):
    recording = record(main="def inner():\n    return {}['x']\ndef outer():\n    return inner()\nouter()\n")
    assert [s.code for s in questions.why(recording).stack] == ["outer()", "return inner()", "return {}['x']"]


def test_recursion_and_generators(record):
    recording = record(
        main="""
        def depth(n):
            if n == 0:
                return 0
            return 1 + depth(n - 1)
        def odd(numbers):
            for number in numbers:
                if number % 2 == 1:
                    yield number
        assert depth(3) == 3
        found = list(odd([1, 2, 3]))
        assert found == [1]
        """
    )
    assert "found = list(odd([1, 2, 3]))" in codes(recording)


def test_the_trail_ends_and_keeps_its_limit(record):
    recording = record(main="x = 0\nfor i in range(200):\n    x = x + i\nassert x == 1\n")
    assert len(codes(recording, limit=5)) <= 5
    assert len(codes(recording, limit=60)) <= 60
