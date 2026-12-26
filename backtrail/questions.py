"""The questions that can be asked about a recording.

Every function returns plain data. `text.py` turns it into words for the AI,
and the trail view in `ui/` draws it.
"""

from __future__ import annotations

import itertools
from collections import Counter
from dataclasses import dataclass, field

from .recording import File, Recording, Source, Step


class Unanswerable(Exception):
    """The question can't be answered; the message says what to do instead."""


@dataclass
class Trail:
    title: str
    steps: list[Step]
    error: str | None = None
    test: str | None = None
    stack: list[Step] = field(default_factory=list)  # the lines the error passed through


@dataclass
class WhyNot:
    place: str
    code: str
    ran: list[int]  # the steps, if the line did run
    values: list[str] = field(default_factory=list)
    reason: str = ""
    steps: list[Step] = field(default_factory=list)


@dataclass
class Change:
    step: int
    place: str
    function: str
    owner: str
    value: str


@dataclass
class Moment:
    step: Step
    variables: list[Source]
    callers: list[Step]
    lines: list[tuple[int, str]]


@dataclass
class Difference:
    same: int  # how many steps were alike
    value: tuple[Step, Step] | None  # first step with other values
    path: tuple[Step | None, Step | None] | None  # first step that only one run took
    decided: tuple[Step, Step] | None = None  # the last test before the paths split


# ---- why -----------------------------------------------------------------


def why(recording: Recording, step: int | None = None, name: str | None = None, test: str | None = None, limit: int = 12) -> Trail:
    """Follow a value, or the failure, back to where it came from."""
    if step is None:
        found = recording.failure(test)
        if found is None:
            raise Unanswerable(
                "Nothing failed in this run, so say which step you mean. "
                "history, find_value and why_not give you step numbers."
            )
        raised, failed = found
        steps = recording.trail(raised.step, name, limit)
        message = _message(recording, raised, failed, steps[0])
        return Trail("why it failed", steps, message, failed["name"] if failed else None, recording.traceback(raised))
    start = recording.step(step)
    if start is None:
        raise Unanswerable(f"There is no step #{step}. Use a step number from an earlier answer.")
    if name:
        known = [s.text for s in start.sources] + [r[0] for r in start.results]
        if name not in known:
            raise Unanswerable(f"Step #{step} doesn't use {name!r}. It uses: {', '.join(known) or 'nothing'}.")
    return Trail(f"why {name or start.code}", recording.trail(step, name, limit))


def _message(recording: Recording, raised, failed: dict | None, step: Step) -> str:
    error = (failed["error"] if failed else recording.meta.get("error")) or raised.value
    if error == "AssertionError" and step.kind == "Assert":
        # A bare assert says nothing, so say what it compared.
        values = [f"{s.text} is {s.value}" for s in step.sources if len(s.value) < 80]
        error = f"AssertionError: {step.code}" + (f", but {' and '.join(values[:3])}" if values else "")
    return error if len(error) <= 600 else error[:600] + " ..."


# ---- why not -------------------------------------------------------------


def _find_line(recording: Recording, place: str) -> tuple[File, int]:
    name, _, number = place.rpartition(":")
    if not number.isdigit() or not name:
        raise Unanswerable("Write the place as file:line, for example shop.py:21.")
    files = [f for f in recording.files.values() if f.name == name or f.name.endswith("/" + name)]
    if not files:
        raise Unanswerable(f"{name} was not loaded in this run, so nothing in it ran.")
    if len(files) > 1:
        raise Unanswerable("Several files match: " + ", ".join(sorted(f.name for f in files)))
    return files[0], int(number)


def _runs(recording: Recording, file: File, node: int) -> list[tuple[int, int]]:
    """(step, frame) for every time a statement ran."""
    return recording.db.execute(
        "SELECT seq, frame FROM ev WHERE kind = 'S' AND node = ? AND frame IN (SELECT id FROM frames WHERE file = ?) ORDER BY seq",
        (node, file.id),
    ).fetchall()


def why_not(recording: Recording, place: str) -> WhyNot:
    """Say why a line did not run, or when it did."""
    file, line = _find_line(recording, place)
    here = [(n, s) for n, s in file.statements.items() if s["line"] <= line <= s["last"]]
    if not here:
        raise Unanswerable(f"There is no statement on line {line} of {file.name}.")
    node, info = max(here, key=lambda pair: (pair[1]["line"], -pair[1]["last"]))
    answer = WhyNot(f"{file.name}:{info['line']}", file.code(info["line"], info["last"]), [])
    ran = _runs(recording, file, node)
    if ran:
        answer.ran = [step for step, _ in ran]
        shown = answer.ran if len(ran) <= 6 else answer.ran[:3] + answer.ran[-3:]
        answer.steps = [recording.step(s) for s in shown]
        return answer

    # Go outwards until something around the line did run.
    for control, branch in reversed(info["inside"]):
        runs = _runs(recording, file, control)
        if runs:
            _blame_control(recording, file, answer, control, branch, runs, info["line"])
            return answer
    if info["in"]:
        frames = recording.db.execute(
            "SELECT id, seq FROM frames WHERE file = ? AND func = ? ORDER BY seq", (file.id, info["in"])
        ).fetchall()
        if frames:
            _blame_exit(recording, answer, frames[-1][0], len(frames))
            return answer
        _blame_callers(recording, file, answer, info["in"])
        return answer
    answer.reason = "The file was loaded, but it stopped before this line."
    return answer


def _blame_control(recording, file, answer, control, branch, runs, line) -> None:
    """The nearest if, loop or except that ran without reaching the line."""
    around = file.statements[control]
    code = file.code(around["line"], around["last"], 120).rstrip(":")
    where = f"line {around['line']}, `{code}`"
    step, frame = runs[-1]
    times = "once" if len(runs) == 1 else f"{len(runs)} times"
    # Did the program go into the right branch, but leave it too early?
    following = recording.row("frame = ? AND kind = 'S' AND seq > ? ORDER BY seq", frame, step)
    if following:
        info = file.statements.get(following.node, {})
        if [control, branch] in info.get("inside", ()):
            answer.reason = f"The program got into {where}, but left before line {line}."
            _add_exit(recording, answer, frame)
            return
    if around["kind"] in ("If", "While"):
        wanted = "true" if branch == "body" else "false"
        actual = "false" if branch == "body" else "true"
        answer.reason = f"It needs {where} to be {wanted}. That ran {times} and was {actual} every time."
        if branch == "body" and around["kind"] == "While":
            answer.reason = f"It needs {where} to be true. That was checked {times} and never let this line run."
    elif around["kind"] in ("For", "AsyncFor"):
        answer.reason = f"It is inside {where}, which ran, but had nothing to loop over."
    else:
        answer.reason = f"It is inside {where}, which ran {times} but didn't get here."
    shown = {s for s, _ in runs[:2] + runs[-2:]}
    answer.steps = [recording.step(s) for s in sorted(shown)]


def _add_exit(recording, answer, frame) -> None:
    end = recording.row("frame = ? AND kind IN ('R', 'X') ORDER BY seq DESC", frame)
    last = recording.step(end.step) if end else None
    if last:
        how = "an exception left the function there" if end.kind == "X" else "the function returned there"
        answer.reason += f" The last line that ran was {last.line}: {how}."
        answer.steps = [last]


def _blame_exit(recording, answer, frame, count) -> None:
    name = recording.function(recording.frame(frame))
    times = "once" if count == 1 else f"{count} times"
    answer.reason = f"{name} was called {times}, but left before this line."
    _add_exit(recording, answer, frame)


def _blame_callers(recording, file, answer, function) -> None:
    """The function was never called. Which code would have called it?"""
    name = file.functions[function]["name"]
    short = name.rpartition(".")[2]
    answer.reason = f"{name} was never called."
    places = []
    for other in recording.files.values():
        for node, call in other.calls.items():
            if call["name"] == short:
                line = other.expressions[node][2]
                places.append(f"{other.name}:{line}")
    if places:
        more = f" and {len(places) - 5} more" if len(places) > 5 else ""
        answer.reason += f" Calls to something named {short} are at {', '.join(places[:5])}{more}. Ask why_not for one of them."


# ---- history -------------------------------------------------------------


def history(recording: Recording, name: str, where: str | None = None) -> list[Change]:
    """Every value that a variable or attribute had, in order."""
    short = name.rpartition(".")[2]
    is_attribute = "." in name
    rows = []
    if not is_attribute:
        rows += recording.rows("kind IN ('N', 'G') AND key = ?", short)
    rows += recording.rows("kind = 'WA' AND key = ? AND obj IS NOT NULL", short)
    # Lists and dicts also change in place, as in `items.append(x)` or `prices["bread"] = 4`.
    nodes = set()
    for file in recording.files.values():
        for node, entry in file.expressions.items():
            call = file.calls.get(node)
            changed = recording.receiver(entry[1], call) if call else entry[1].partition("[")[0]
            if changed.rpartition(".")[2] == short and changed != entry[1]:
                nodes.add((file.id, node))
    wanted = {node for _, node in nodes}
    if wanted:
        marks = ",".join(map(str, sorted(wanted)))
        rows += [
            r
            for r in recording.rows(f"obj IS NOT NULL AND kind IN ('M', 'WI') AND node IN ({marks})")
            if (recording.frame(r.frame).file, r.node) in nodes
        ]
    out = []
    for row in sorted(rows, key=lambda r: r.seq):
        frame = recording.frame(row.frame)
        file = recording.files[frame.file]
        function = recording.function(frame)
        if where and where not in (function, function.rpartition(".")[2], file.name) and not file.name.endswith("/" + where):
            continue
        start = recording.db.execute("SELECT node, kind FROM ev WHERE seq = ?", (row.step,)).fetchone()
        if start is None:
            continue
        info = file.statements[start[0]] if start[1] == "S" else file.functions[frame.func]
        owner = ""
        if row.kind == "WA":
            owner = f"object {row.obj}"
        value = row.value
        if row.kind == "WI":
            value = f"[{row.key}] = {row.value}"
        out.append(Change(row.step, f"{file.name}:{info['line']}", function, owner, value))
    if not out:
        raise Unanswerable(f"Nothing named {name!r} was set" + (f" in {where}." if where else " in the recorded code."))
    return out


# ---- find a value --------------------------------------------------------


def find_value(recording: Recording, value: str, limit: int = 8) -> tuple[int, list[Step]]:
    """The first moments at which a value appeared."""
    rows: list[int] = []
    for written in dict.fromkeys([value, repr(value)]):
        found = recording.db.execute(
            "SELECT step, min(seq) FROM ev WHERE value = ? AND kind != 'S' GROUP BY step ORDER BY 2", (written,)
        ).fetchall()
        if found:
            rows = [step for step, _ in found]
            break
    if not rows:
        raise Unanswerable(f"The value {value} never appeared. Write it as Python shows it, for example 12.0 or 'abc'.")
    steps, seen = [], Counter()
    for number in rows:
        step = recording.step(number)
        if step is None or seen[(step.file, step.line)] >= 1:
            continue
        seen[(step.file, step.line)] += 1
        steps.append(step)
        if len(steps) == limit:
            break
    return len(rows), steps


# ---- look at one moment --------------------------------------------------


def look(recording: Recording, number: int) -> Moment:
    """Everything that is known about one moment."""
    step = recording.step(number)
    if step is None:
        raise Unanswerable(f"There is no step #{number}.")
    latest = recording.db.execute(
        "SELECT key, value, step, vobj, max(seq) FROM ev WHERE frame = ? AND kind = 'N' AND seq < ? GROUP BY key ORDER BY 5",
        (step.frame, number + 1 if step.kind != "Enter" else number + 10_000),
    ).fetchall()
    variables = []
    for key, value, set_at, obj, _ in latest:
        if step.kind == "Enter" and set_at != number:
            continue
        if obj is not None:
            value = recording._seen(obj, number + 1) if step.kind != "Enter" else value
        variables.append(Source(key, value, set_at))
    callers = []
    frame = recording.frame(step.frame)
    while frame.parent_step and len(callers) < 12:
        caller = recording.step(frame.parent_step)
        if caller is None:
            break
        callers.append(caller)
        frame = recording.frame(frame.parent)
    file = recording.files[recording.frame(step.frame).file]
    first, last = max(1, step.line - 4), min(len(file.lines), step.last + 4)
    return Moment(step, variables, callers, [(n, file.lines[n - 1]) for n in range(first, last + 1)])


# ---- compare -------------------------------------------------------------


def compare(one: Recording, two: Recording, test: str | None = None) -> Difference:
    """The first moment at which two runs went different ways."""
    left, right = _story(one, test), _story(two, test)
    same = 0
    value = decided = None
    for a, b in itertools.zip_longest(left, right):
        if a is None or b is None:  # one run went on after the other had ended
            return Difference(same, value, (a and one.step(a), b and two.step(b)), decided)
        first, second = one.step(a), two.step(b)
        if first is None or second is None:
            break
        if (first.file, first.function, first.code) != (second.file, second.function, second.code):
            return Difference(same, value, (first, second), decided)
        if value is None and first.results != second.results:
            value = first, second
        if first.kind in ("If", "While", "For"):
            decided = first, second
        same += 1
    return Difference(same, value, None)


def _story(recording: Recording, test: str | None):
    """The steps of the first (matching) test, or of the whole program."""
    first, last = 0, recording.meta.get("rows", 1 << 62)
    for entry in recording.tests:
        if not test or test in entry["name"]:
            first, last = entry["first"], entry["last"]
            break
    for (number,) in recording.db.execute(
        "SELECT seq FROM ev WHERE seq BETWEEN ? AND ? AND kind = 'S' ORDER BY seq", (first, last)
    ):
        yield number

