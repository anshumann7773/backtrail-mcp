"""Reads a recording and answers questions about it.

The recorder only wrote down rows. Here they get a meaning: which statement a
row belongs to, which values it used, and where each of those values came from.
"""

from __future__ import annotations

import heapq
import itertools
import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field, replace
from functools import cached_property, lru_cache
from pathlib import Path

from .recorder.rewrite import MUTATING_FUNCTIONS

INDEXES = """
CREATE INDEX IF NOT EXISTS by_step ON ev (step);
CREATE INDEX IF NOT EXISTS by_obj ON ev (obj, key, seq) WHERE obj IS NOT NULL AND kind IN ('WA', 'WI', 'M');
CREATE INDEX IF NOT EXISTS by_value ON ev (vobj, seq) WHERE vobj IS NOT NULL;
CREATE INDEX IF NOT EXISTS by_name ON ev (key, frame, seq) WHERE kind IN ('N', 'G');
CREATE INDEX IF NOT EXISTS by_node ON ev (node, seq) WHERE kind = 'S';
CREATE INDEX IF NOT EXISTS by_end ON ev (frame, seq) WHERE kind IN ('R', 'X', 'S', 'E');
CREATE INDEX IF NOT EXISTS frames_by_caller ON frames (parent_step);
CREATE INDEX IF NOT EXISTS frames_by_func ON frames (file, func);
"""

# Functions, classes and modules are rarely the reason for a wrong value.
# An empty container is mostly just the start of a list that was filled later.
EMPTY = ("[]", "{}", "()", "''", "set()")
DULL = ("<function ", "<class ", "<module ", "<super>")


@dataclass(frozen=True)
class Row:
    seq: int
    frame: int
    step: int
    node: int
    kind: str
    obj: int | None
    key: str | None
    value: str | None
    vobj: int | None


@dataclass(frozen=True)
class Frame:
    id: int
    file: int
    func: int
    parent: int | None
    parent_step: int | None
    call_node: int | None
    seq: int


@dataclass
class Source:
    """A value that a statement used, and the step that made it."""

    text: str  # as written in the code, for example `self.price`
    value: str
    step: int | None = None  # where it came from
    part: tuple[int, int] | None = None  # which part of that step matters
    note: str = ""
    via: list[int] = field(default_factory=list)  # calls that only handed the value on
    node: int = 0  # where in the statement it is


@dataclass
class Step:
    """One statement at one moment."""

    id: int
    file: str
    line: int
    last: int
    function: str
    code: str
    frame: int
    kind: str
    sources: list[Source] = field(default_factory=list)
    results: list[tuple[str, str]] = field(default_factory=list)
    because: Source | None = None  # the if or loop that let it run

    @property
    def place(self) -> str:
        return f"{self.file}:{self.line}"


def _within(sources: list[Source], part: tuple[int, int] | None) -> list[Source]:
    """Only the values that one part of a statement used."""
    return [s for s in sources if part[0] <= s.node <= part[1]] if part else sources


class File:
    def __init__(self, number: int, path: str, source: str, table: dict, root: str):
        self.id = number
        self.path = path
        self.name = path[len(root) :] if path.startswith(root) else path
        self.lines = source.splitlines()
        self.statements = {int(k): v for k, v in table["statements"].items()}
        self.expressions = {int(k): v for k, v in table["expressions"].items()}
        self.functions = {int(k): v for k, v in table["functions"].items()}
        self.calls = {int(k): v for k, v in table["calls"].items()}

    def code(self, first: int, last: int, limit: int = 200) -> str:
        text = " ".join(line.strip() for line in self.lines[first - 1 : last])
        return text if len(text) <= limit else text[: limit - 3] + "..."


class Recording:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.executescript(INDEXES)
        self.meta = {k: json.loads(v) for k, v in self.db.execute("SELECT key, value FROM meta")}
        self.root = self.meta["root"]
        self.step = lru_cache(maxsize=4096)(self._step)
        self.frame = lru_cache(maxsize=4096)(self._frame)

    def close(self) -> None:
        self.db.close()

    # ---- rows ------------------------------------------------------------

    def rows(self, where: str, *values) -> list[Row]:
        return [Row(*r) for r in self.db.execute(f"SELECT * FROM ev WHERE {where}", values)]

    def row(self, where: str, *values) -> Row | None:
        found = self.db.execute(f"SELECT * FROM ev WHERE {where} LIMIT 1", values).fetchone()
        return Row(*found) if found else None

    def _frame(self, number: int) -> Frame:
        columns = "id, file, func, parent, parent_step, call_node, seq"
        return Frame(*self.db.execute(f"SELECT {columns} FROM frames WHERE id = ?", (number,)).fetchone())

    @cached_property
    def files(self) -> dict[int, File]:
        return {
            number: File(number, path, source, json.loads(table), self.root)
            for number, path, source, table in self.db.execute("SELECT * FROM files")
        }

    @cached_property
    def tests(self) -> list[dict]:
        names = ("name", "outcome", "error", "exception", "first", "last")
        return [dict(zip(names, r)) for r in self.db.execute("SELECT * FROM tests ORDER BY last")]

    @cached_property
    def size(self) -> int:
        return self.db.execute("SELECT count(*) FROM ev WHERE kind = 'S'").fetchone()[0]

    def function(self, frame: Frame) -> str:
        return self.files[frame.file].functions[frame.func]["name"]

    # ---- one statement ---------------------------------------------------

    def _step(self, number: int) -> Step | None:
        """Everything about the statement that started at `number`."""
        start = self.row("seq = ?", number)
        if start is None or start.kind not in ("S", "E"):
            return None
        frame = self.frame(start.frame)
        file = self.files[frame.file]
        if start.kind == "E":
            return self._entry(start, frame, file)
        info = file.statements[start.node]
        step = Step(
            id=number,
            file=file.name,
            line=info["line"],
            last=info["last"],
            function=self.function(frame),
            code=file.code(info["line"], info["last"]),
            frame=frame.id,
            kind=info["kind"],
        )
        rows = self.rows("step = ? AND frame = ? ORDER BY seq", number, frame.id)
        step.sources = self._sources(start, frame, file, info, rows)
        step.results = self._results(file, info, rows)
        step.because = self._because(start, file, info)
        return step

    def _entry(self, start: Row, frame: Frame, file: File) -> Step:
        """The start of a function. Its parameters come from the caller."""
        info = file.functions[frame.func]
        return Step(
            id=start.seq,
            file=file.name,
            line=info["line"],
            last=info["line"],
            function=info["name"],
            code=file.code(info["line"], info["line"]),
            frame=frame.id,
            kind="Enter",
            results=[
                (r.key, r.value)
                for r in self.rows("step = ? AND frame = ? AND kind = 'N' ORDER BY seq", start.seq, frame.id)
            ],
        )

    def _results(self, file: File, info: dict, rows: list[Row]) -> list[tuple[str, str]]:
        """What the statement set, returned or decided."""
        out = []
        for row in rows:
            if row.kind in ("N", "G"):
                out.append((row.key, row.value))
            elif row.kind in ("WA", "WI"):
                out.append((self._text(file, row.node), row.value))
            elif row.kind == "M":
                out.append((self._changed(file, row), row.value))
            elif row.kind == "R" and info["kind"] == "Return":
                out.append(("returned", row.value))
            elif row.kind == "Y":
                out.append(("yielded", row.value))
            elif row.kind == "T":
                out.append(("test", row.value))
            elif row.kind == "X":
                out.append(("raised", row.value))
        return out

    def _text(self, file: File, node: int) -> str:
        entry = file.expressions.get(node)
        return entry[1] if entry else "?"

    def _changed(self, file: File, row: Row) -> str:
        """`items` for the call `items.append(x)`."""
        text = self._text(file, row.node)
        call = file.calls.get(row.node)
        if call:
            return self.receiver(text, call)
        return text.partition("[")[0] or text

    @staticmethod
    def receiver(text: str, call: dict) -> str:
        """What a call works on: `items` in `items.append(x)` and in `heappush(items, x)`."""
        if call["name"] in MUTATING_FUNCTIONS and call["args"]:
            return call["args"][0][3]
        return text.rpartition(f".{call['name']}(")[0]

    def _sources(self, start: Row, frame: Frame, file: File, info: dict, rows: list[Row]) -> list[Source]:
        """The values that this statement read, in the order they were read."""
        found: list[tuple[int, Source]] = []
        seen = set()
        for name, node, place in info["reads"]:
            if name in seen:
                continue
            seen.add(name)
            source = self._name(name, place, frame, file, start.seq)
            if source and not source.value.startswith(DULL):
                found.append((node, source))
        bases, targets = set(), set()
        for row in rows:
            # In `self.price` and `cart.total()`, the result matters, not all of self or cart.
            if row.kind in ("WA", "WI"):
                targets.add(row.node + 1)
            if row.kind == "A" or row.kind == "C" and row.key:
                bases.add(row.node + (2 if row.node in file.calls else 1))
        for row in rows:
            text = self._text(file, row.node) if row.node else ""
            if row.kind not in ("A", "I", "C", "P") or (text, row.value) in seen:
                continue
            seen.add((text, row.value))
            if row.value.startswith(DULL):
                continue
            source = Source(text, row.value)
            if row.kind == "A":
                self._attribute(source, row)
            elif row.kind == "I":
                self._item(source, row)
            elif row.kind == "C":
                if row.key:
                    self._result_of(source, int(row.key))
                elif info["kind"] == "Expr" and row.value == "None":
                    continue
                else:
                    self._through_builtin(source, row)
            if source.step is None:
                # Nothing known about the result, so the object it was asked from is all there is.
                bases.discard(row.node + (2 if row.node in file.calls else 1))
            found.append((row.node, source))
        found.sort(key=lambda pair: pair[0])
        for node, source in found:
            source.node = node
        found = [pair for pair in found if pair[0] not in targets or not pair[1].text.isidentifier()]
        without_bases = [pair for pair in found if pair[0] not in bases or not pair[1].text.isidentifier()]
        if without_bases:
            found = without_bases
        if info["kind"] in ("For", "AsyncFor"):
            self._loop_item(start, frame, rows, found)
        if info["kind"] == "ExceptHandler" or info["kind"] == "Raise" and file.code(info["line"], info["last"]) == "raise":
            source = self._caught(start, file, info)
            if source:
                found.insert(0, (0, source))
        return [source for _, source in found]

    # ---- where a value came from -----------------------------------------

    def _definition(self, name: str, place: int, frame: Frame, file: File, before: int) -> Row | None:
        """The last time a variable was set before this moment."""
        if place == frame.func:
            own = self.row("kind = 'N' AND key = ? AND frame = ? AND seq < ? ORDER BY seq DESC", name, frame.id, before)
        else:
            func = 0 if place < 0 else place
            own = self.row(
                "kind = 'N' AND key = ? AND seq < ? AND frame IN (SELECT id FROM frames WHERE file = ? AND func = ?)"
                " ORDER BY seq DESC",
                name,
                before,
                file.id,
                func,
            )
        shared = self.row(
            "kind = 'G' AND key = ? AND seq < ? AND frame IN (SELECT id FROM frames WHERE file = ?) ORDER BY seq DESC",
            name,
            before,
            file.id,
        )
        return max((r for r in (own, shared) if r), key=lambda r: r.seq, default=None)

    def _name(self, name: str, place: int, frame: Frame, file: File, before: int) -> Source | None:
        row = self._definition(name, place, frame, file, before)
        if row is None:
            return None
        source = Source(name, row.value, row.step)
        if row.vobj is not None:
            change = self._last_change(row.vobj, row.seq, before)
            if change:
                source.step, source.note = change.step, "last changed"
                source.value = change.value if change.kind == "M" else self._seen(row.vobj, before)
            else:
                # Show the object as it was last seen, not as it was when the variable was set.
                source.value = self._seen(row.vobj, before)
        if source.step == row.step:
            self._pair(source, row, file)
        row = self._through_parameter(source, row)
        self._through_import(source, row)
        return source

    def _through_parameter(self, source: Source, row: Row) -> Row:
        """A parameter comes from an argument in the caller: go straight there.

        Often the caller got the value as a parameter too and only hands it on.
        Such calls are collected in `via`, up to the one that made the value.
        Returns the row that set the first of these names.
        """
        while True:
            frame = self.frame(row.frame)
            if source.step != row.step or row.step != frame.seq or frame.parent_step is None:
                return row
            source.step, source.part, source.note = frame.parent_step, None, "argument"
            argument = self._argument(row.key, frame)
            if argument is None:
                return row
            _, first, last, text = argument
            source.part = (first, last)
            caller = self.frame(frame.parent)
            file = self.files[caller.file]
            start = self.row("seq = ?", frame.parent_step)
            info = file.statements.get(start.node) if start and start.kind == "S" else None
            read = next((r for r in info["reads"] if r[1] == first), None) if info and first == last else None
            before = self._definition(read[0], read[2], caller, file, frame.parent_step) if read else None
            if before is None or before.value != row.value and before.vobj != row.vobj:
                return row
            source.via.append(frame.parent_step)
            source.step, source.part, row = before.step, None, before

    def _argument(self, name: str, frame: Frame) -> list | None:
        """The argument in the caller that became this parameter."""
        if not frame.call_node:
            return None
        call = self.files[self.frame(frame.parent).file].calls.get(frame.call_node)
        function = self.files[frame.file].functions[frame.func]
        names = function["params"]
        if call is None or name not in names:
            return None
        position = names.index(name)
        if function["class"] and names[0] in ("self", "cls"):
            position -= 1
        if any(a[0] == "*" for a in call["args"][: position + 1]):
            return None
        return next((a for a in call["args"] if a[0] in (str(position), name)), None)

    def _pair(self, source: Source, row: Row, file: File) -> None:
        """After `self.a, self.b = a, b`, only one value on the right matters."""
        start = self.row("seq = ?", row.step)
        info = file.statements.get(start.node, {}) if start and start.kind == "S" else {}
        for name, first, last in info.get("pairs", ()):
            if name == row.key:
                source.part = (first, last)

    def _through_import(self, source: Source, row: Row) -> None:
        """`from settings import LIMIT`: go to the line in settings.py."""
        if source.step != row.step:
            return
        file = self.frame(row.frame).file
        info = self.files[file].statements.get(row.node, {})
        original = info.get("from", {}).get(row.key)
        if not original or row.value.startswith(DULL):
            return
        there = self.row(
            "kind = 'N' AND key = ? AND value = ? AND seq < ? AND frame NOT IN (SELECT id FROM frames WHERE file = ?) ORDER BY seq DESC",
            original,
            row.value,
            row.seq,
            file,
        )
        if there:
            source.step = there.step

    def _last_change(self, obj: int, after: int, before: int) -> Row | None:
        """The last time a list, dict or set was changed in place."""
        return self.row(
            "obj = ? AND kind IN ('M', 'WI') AND seq > ? AND seq < ? ORDER BY seq DESC", obj, after, before
        )

    def _seen(self, obj: int, before: int) -> str:
        """The latest picture of an object before a moment."""
        return self.row("vobj = ? AND seq < ? ORDER BY seq DESC", obj, before).value

    def _attribute(self, source: Source, row: Row) -> None:
        if row.obj is None:
            return
        write = self.row("obj = ? AND key = ? AND kind = 'WA' AND seq < ? ORDER BY seq DESC", row.obj, row.key, row.seq)
        if write is None:
            source.note = "never set in the recorded code"
            first = self.row("vobj = ? ORDER BY seq", row.vobj) if row.vobj is not None else None
            if first and first.step != row.step:
                source.step = first.step
                source.note = "raised at" if first.kind == "X" else "first seen at"
            return
        source.step = write.step
        self._pair(source, write, self.files[self.frame(write.frame).file])
        if row.vobj is not None:
            change = self._last_change(row.vobj, write.seq, row.seq)
            if change:
                source.step, source.part, source.note = change.step, None, "last changed"
        elif write.value != row.value:
            source.note = f"was set to {write.value} there, then changed outside the recorded code"

    def _item(self, source: Source, row: Row) -> None:
        if row.obj is None:
            return
        write = self.row("obj = ? AND key = ? AND kind = 'WI' AND seq < ? ORDER BY seq DESC", row.obj, row.key, row.seq)
        if write and write.value == row.value:
            source.step = write.step
        else:
            source.step = self._element(row.obj, row.value, row.vobj, row.seq)

    def _element(self, obj: int, value: str, vobj: int | None, before: int) -> int | None:
        """The step that put this value into a container."""
        changes = self.rows("obj = ? AND kind IN ('M', 'WI') AND seq < ? ORDER BY seq DESC LIMIT 200", obj, before)
        for change in changes:
            if change.kind == "WI":
                if change.vobj == vobj if vobj else change.value == value:
                    return change.step
            elif self._uses(change, value, vobj):
                return change.step
        first = self.row("vobj = ? ORDER BY seq", obj)
        if first is None:
            return None
        if first.kind == "R" or first.kind in ("N", "C", "WA", "A", "I", "P", "L"):
            return first.step
        return None

    def _uses(self, change: Row, value: str, vobj: int | None) -> bool:
        """Did the statement of this change use the value?"""
        if vobj is not None:
            if self.row("step = ? AND frame = ? AND vobj = ? AND kind != 'M'", change.step, change.frame, vobj):
                return True
        elif self.row("step = ? AND frame = ? AND value = ? AND kind != 'M'", change.step, change.frame, value):
            return True
        frame = self.frame(change.frame)
        file = self.files[frame.file]
        start = self.row("seq = ?", change.step)
        info = file.statements.get(start.node) if start else None
        for name, _, place in info["reads"] if info else ():
            row = self._definition(name, place, frame, file, change.step)
            if row and (row.vobj == vobj if vobj is not None else row.value == value):
                return True
        return False

    def _loop_item(self, start: Row, frame: Frame, rows: list[Row], found: list) -> None:
        """In `for item in items`, say which step put this item into items."""
        items = [r for r in rows if r.kind == "N"]
        over = self.row(
            "step IN (SELECT seq FROM ev WHERE node = ? AND kind = 'S' AND seq <= ? AND frame = ? ORDER BY seq DESC LIMIT 100000)"
            " AND kind = 'L' AND frame = ? AND key = ? ORDER BY seq DESC",
            start.node,
            start.seq,
            frame.id,
            frame.id,
            str(start.node),
        )
        if not items or over is None or over.vobj is None:
            return
        for item in items[:4]:
            step = self._element(over.vobj, item.value, item.vobj, start.seq)
            if step and step != start.seq:
                source = Source(f"{item.key} (this round)", item.value, step, note="put in")
                source.node = 0
                found.insert(0, (0, source))

    def _caught(self, start: Row, file: File, info: dict) -> Source | None:
        """Where the exception of an `except` block, or of a bare `raise` in it, came from."""
        error = self.row("kind = 'N' AND step = ? AND frame = ?", start.seq, start.frame)
        if info["kind"] == "ExceptHandler":
            # The last statement of the try block is the one that failed.
            before = self.row("kind = 'S' AND frame = ? AND seq < ? ORDER BY seq DESC", start.frame, start.seq)
            if before is None:
                return None
            if error is None:
                error = self.row(
                    "kind = 'X' AND seq < ? AND seq > ? AND frame IN (SELECT id FROM frames WHERE parent_step = ?) ORDER BY seq DESC",
                    start.seq,
                    before.seq,
                    before.seq,
                )
            raised = self._raised(error.vobj) if error else None
            if raised and raised.seq > start.seq:  # it came from code that isn't recorded, and left this function later
                raised = None
            return Source("the exception", error.value if error else "caught", raised.step if raised else before.seq, note="raised at")
        for node, _ in reversed(info["inside"]):
            if file.statements[node]["kind"] == "ExceptHandler":
                handler = self.row(
                    "kind = 'S' AND node = ? AND frame = ? AND seq < ? ORDER BY seq DESC", node, start.frame, start.seq
                )
                raised = self.row("kind = 'X' AND step = ?", start.seq)
                return Source("the exception", raised.value if raised else "caught", handler.seq, note="caught at") if handler else None
        return None

    def _result_of(self, source: Source, child: int) -> None:
        """A call's value comes from the return statement in the function."""
        end = self.row("frame = ? AND kind IN ('R', 'X') ORDER BY seq DESC", child)
        frame = self.frame(child)
        if self.function(frame).endswith("__init__"):
            source.step, source.note = frame.seq, "built by"
        elif end and end.kind == "R":
            source.step = end.step

    def _through_builtin(self, source: Source, row: Row) -> None:
        """`str(order)` runs `Order.__str__`, `sorted(x, key=price)` runs `price`: go to the last one that gave this value."""
        same = "vobj = ?" if row.vobj is not None else "value = ?"
        end = self.row(
            f"kind = 'R' AND {same} AND seq < ? AND seq > ? AND frame IN (SELECT id FROM frames WHERE parent_step = ?) ORDER BY seq DESC",
            row.vobj if row.vobj is not None else row.value,
            row.seq,
            row.step,
            row.step,
        )
        if end:
            source.step = end.step

    def _because(self, start: Row, file: File, info: dict) -> Source | None:
        """The nearest if, while or except that let the statement run."""
        for node, branch in reversed(info["inside"]):
            around = file.statements[node]
            if around["kind"] not in ("If", "While", "ExceptHandler", "Match"):
                continue
            test = self.row(
                "kind = 'S' AND node = ? AND frame = ? AND seq < ? ORDER BY seq DESC", node, start.frame, start.seq
            )
            if test is None:
                continue
            code = file.code(around["line"], around["last"], 120).rstrip(":")
            if around["kind"] in ("ExceptHandler", "Match"):
                value = "taken"
            else:
                value = "true" if branch == "body" else "false"
            return Source(code, value, test.seq)
        frame = self.frame(start.frame)
        if frame.func and frame.parent_step is not None:
            return Source(self.function(frame), "called", frame.parent_step)
        return None

    # ---- the story of a value --------------------------------------------

    def failure(self, test: str | None = None) -> tuple[Row, dict | None] | None:
        """The moment the (first) failing test or the program went wrong."""
        for entry in self.tests:
            if entry["outcome"] != "failed" or (test and test not in entry["name"]):
                continue
            raised = self._raised(entry["exception"])
            if raised:
                return raised, entry
        raised = self._raised(self.meta.get("exception"))
        return (raised, None) if raised else None

    def _raised(self, exception: int | None) -> Row | None:
        """The innermost recorded line of an exception."""
        if exception is None:
            return None
        return self.row("vobj = ? AND kind = 'X' ORDER BY seq", exception)

    def traceback(self, raised: Row) -> list[Step]:
        """The lines an exception passed through, from the test or the program down to the error."""
        floor = self._test_start(raised.step)
        rows = self.rows("vobj = ? AND kind = 'X' AND step >= ? ORDER BY seq DESC", raised.vobj, floor)
        steps = [self.step(number) for number in dict.fromkeys(r.step for r in rows)]
        return [s for s in steps if s]

    def trail(self, start: int, name: str | None = None, limit: int = 12) -> list[Step]:
        """Follow the values of a step backwards, the likeliest first.

        Plain values such as -6 or None come before whole objects, and both
        before the conditions that let a line run.
        """
        floor = self._test_start(start)
        out: dict[int, Step] = {}
        visits: Counter = Counter()  # rounds of the same loop look alike
        order = itertools.count()
        queue = [(0, next(order), start, None)]
        done = set()
        while queue and len(out) < limit:
            cost, _, number, part = heapq.heappop(queue)
            if (number, part) in done or (number, None) in done:
                continue
            done.add((number, part))
            step = self.step(number)
            if step is None or step.id < floor:
                continue
            place = (step.frame, step.line)
            if number not in out:
                visits[place] += 1
                if visits[place] > 2:
                    continue
            sources = step.sources
            sources = _within(sources, part)
            if name and number == start:
                sources = [s for s in sources if s.text == name] or sources
            if number in out:
                known = out[number].sources
                known.extend(s for s in sources if s not in known)
            else:
                out[number] = replace(step, sources=list(sources))
            for source in sources:
                if source.step and source.step != number:
                    if self.is_plain(source):
                        continue  # nothing behind it, so the line above already says it all
                    price = 3 if source.value.startswith("<") or source.note == "built by" else 2 if source.value in EMPTY else 1
                    heapq.heappush(queue, (cost + price, next(order), source.step, source.part))
            if step.because and step.because.step:
                price = 3 if step.because.value == "called" else 2
                heapq.heappush(queue, (cost + price, next(order), step.because.step, None))
        return list(out.values())

    def is_plain(self, source: Source) -> bool:
        """True if a value was simply written in the code, as in `total = 0` or `add("bread", 420)`."""
        step = self.step(source.step) if source.step else None
        if step is None or step.kind == "Enter" or _within(step.sources, source.part):
            return False
        return step.because is None or step.because.value == "called"  # else the condition behind it matters

    def _test_start(self, step: int) -> int:
        """The first row of the test around a step. The test runner is not part of the story."""
        for test in self.tests:
            if test["first"] <= step <= test["last"]:
                name = re.split(r"[.:\[ ]", test["name"].partition("[")[0])[-1]
                entered = self.db.execute(
                    "SELECT seq, file, func FROM frames WHERE seq BETWEEN ? AND ? AND func > 0", (test["first"], step)
                )
                for seq, file, func in entered:
                    if self.files[file].functions[func]["name"].rpartition(".")[2] == name:
                        return seq
                return 0
        return 0
