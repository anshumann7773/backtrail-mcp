"""Writes down what a program does while it runs.

The rewritten program calls the one-letter methods of `Recorder`. Each call
adds one row to a list, and the list goes to a SQLite file now and then. All
thinking about the rows happens later, in the MCP server, so that the program
is slowed down as little as possible.

A row is (seq, frame, step, node, kind, obj, key, value, vobj):
    seq    position in time, counting every row
    frame  which function call
    step   the seq at which the current statement started
    node   number of the syntax node, see rewrite.py
    kind   what happened, see KINDS
    obj    the object that was read or changed
    key    the attribute, index or variable name
    value  a short picture of the value
    vobj   which object the value is, for values that can change
"""

import builtins
import itertools
import json
import os
import sqlite3
import sys
import threading
import types
import weakref

from .values import ATOMS, picture

KINDS = {
    "S": "a statement starts",
    "N": "a variable is set",
    "G": "a global or nonlocal variable is set",
    "A": "an attribute is read",
    "I": "an item is read",
    "C": "a call gave a result",
    "P": "a part of a test was computed",
    "T": "a test was decided",
    "L": "a loop starts over something",
    "WA": "an attribute is set",
    "WI": "an item is set",
    "M": "an object is changed in place",
    "E": "a function is entered",
    "R": "a function returns",
    "Y": "a generator gives a value",
    "X": "an exception leaves a function",
}

SCHEMA = """
PRAGMA journal_mode = OFF;
PRAGMA synchronous = OFF;
CREATE TABLE ev (seq INTEGER PRIMARY KEY, frame INT, step INT, node INT, kind TEXT, obj INT, key TEXT, value TEXT, vobj INT);
CREATE TABLE frames (id INTEGER PRIMARY KEY, file INT, func INT, parent INT, parent_step INT, call_node INT, seq INT, thread INT);
CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT, source TEXT, map TEXT);
CREATE TABLE tests (id TEXT, outcome TEXT, error TEXT, exception INT, first INT, last INT);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
"""

FLUSH_AT = 40_000
SWEEP_AT = 20_000

# Values that are never worth following as objects.
PLAIN = ATOMS | {
    types.FunctionType,
    types.BuiltinFunctionType,
    types.MethodType,
    range,
    slice,
}
KEY_TYPES = (str, int, float, bool, type(None), bytes)


class Frame:
    """One running function call."""

    __slots__ = ("id", "file", "step", "held", "keys", "children", "code", "python_id")

    def __init__(self, number, file, code, python_id):
        self.id = number
        self.file = file
        self.step = 0
        self.held = {}  # node -> the object whose attribute or item is used
        self.keys = {}  # node -> the index that is used
        self.children = {}  # node -> the last function call it started
        self.code = code
        self.python_id = python_id


class Recorder:
    def __init__(self, path, limit=3_000_000):
        self.rows = []
        self.frame_rows = []
        self.clock = itertools.count(1)
        self.frame_numbers = itertools.count(1)
        self.active = {}  # id of a Python frame -> Frame
        self.objects = {}  # id of an object -> (number, object or weak reference, weak?)
        self.object_numbers = itertools.count(1)
        self.sweep_at = SWEEP_AT
        self.call_positions = {}  # file id -> {position: node}
        self.call_names = {}  # file id -> {line: [(name, node)]}, before Python 3.11
        self.code_positions = {}
        self.limit = limit
        self.stopped = False
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.executescript(SCHEMA)
        self.dropped_before = 0
        self.last = 0
        if hasattr(os, "register_at_fork"):
            os.register_at_fork(after_in_child=self._forked)

    # ---- objects ---------------------------------------------------------

    def number(self, value):
        """A number that belongs to this object alone, or None for plain values.

        id() is not enough, because Python gives the id of a dead object to a
        new one.
        """
        if type(value) in PLAIN:
            return None
        key = id(value)
        known = self.objects.get(key)
        if known is not None and (known[1]() if known[2] else known[1]) is value:
            return known[0]
        number = next(self.object_numbers)
        try:
            self.objects[key] = (number, weakref.ref(value), True)
        except TypeError:
            # Lists and dicts have no weak references. Holding them is safe:
            # _sweep lets go of those that nobody else uses.
            self.objects[key] = (number, value, False)
        if len(self.objects) > self.sweep_at:
            self._sweep()
        return number

    def _sweep(self):
        with self.lock:
            for key, known in list(self.objects.items()):
                if known[2]:
                    if known[1]() is None:
                        del self.objects[key]
                elif sys.getrefcount(known[1]) <= 2:
                    del self.objects[key]
            self.sweep_at = max(SWEEP_AT, 2 * len(self.objects))

    def _row(self, frame, node, kind, obj, key, value):
        """Add a row for a value."""
        self.rows.append(
            (next(self.clock), frame.id, frame.step, node, kind, obj, key, picture(value), self.number(value))
        )

    @staticmethod
    def _key(key):
        if type(key) in KEY_TYPES:
            return repr(key) if len(repr(key)) < 80 else picture(key)
        return "*" if type(key) is slice else picture(key)

    # ---- called by the rewritten program ---------------------------------

    def s(self, frame, node):
        """A statement starts."""
        frame.step = seq = next(self.clock)
        self.rows.append((seq, frame.id, seq, node, "S", None, None, None, None))
        if len(self.rows) > FLUSH_AT:
            self.flush()

    def n(self, frame, node, names, values):
        """Variables have new values."""
        for name, value in zip(names, values):
            self._row(frame, node, "N", None, name, value)

    def g(self, frame, node, names, values):
        """The same for global and nonlocal variables."""
        for name, value in zip(names, values):
            self._row(frame, node, "G", None, name, value)

    def nw(self, frame, node, name, value):
        """The := operator."""
        self._row(frame, node, "N", None, name, value)
        return value

    def o(self, frame, node, obj):
        """Hold on to an object until its attribute or item is known."""
        frame.held[node] = obj
        return obj

    def oa(self, frame, node, obj, name):
        """The same for `obj.name += ...`, which reads the attribute first."""
        frame.held[node] = obj
        found, value = _stored(obj, name)
        if found:
            self._row(frame, node, "A", self.number(obj), name, value)
        return obj

    def k(self, frame, node, key):
        """Hold on to an index."""
        frame.keys[node] = key
        return key

    def ok(self, frame, node, obj, key):
        """Hold on to both, for dict.__setitem__(obj, key, value)."""
        frame.held[node] = obj
        frame.keys[node] = key
        return key

    def si(self, frame, node, value):
        """dict.__setitem__(...) or dict.__delitem__(...) has run."""
        frame.children.pop(node, None)
        self.wi(frame, node)
        return value

    def ki(self, frame, node, key):
        """The same for `obj[key] += ...`."""
        frame.keys[node] = key
        obj = frame.held.get(node)
        if type(obj) in (list, dict):
            try:
                value = obj[key]
            except Exception:
                return key
            self._row(frame, node, "I", self.number(obj), self._index(obj, key), value)
        return key

    def _index(self, obj, key):
        """x[-1] and x[4] can be the same item, so negative numbers are resolved."""
        if type(key) is int and key < 0 and issubclass(type(obj), (list, tuple)):
            key += list.__len__(obj) if issubclass(type(obj), list) else tuple.__len__(obj)
        return self._key(key)

    def a(self, frame, node, name, value):
        """An attribute was read."""
        obj = frame.held.pop(node, None)
        child = frame.children.pop(node, None)
        if child is not None:  # a property ran code
            self._row(frame, node, "C", None, str(child), value)
        elif type(obj) is types.ModuleType:
            if type(value) in ATOMS:
                self._row(frame, node, "A", None, name, value)
        else:
            self._row(frame, node, "A", self.number(obj), name, value)
        return value

    def i(self, frame, node, value):
        """An item was read."""
        obj = frame.held.pop(node, None)
        key = frame.keys.pop(node, slice(None))
        child = frame.children.pop(node, None)
        if child is not None:
            self._row(frame, node, "C", None, str(child), value)
        else:
            self._row(frame, node, "I", self.number(obj), self._index(obj, key), value)
        return value

    def c(self, frame, node, value):
        """A call gave this result."""
        child = frame.children.pop(node, None)
        self._row(frame, node, "C", None, None if child is None else str(child), value)
        return value

    def m(self, frame, node, method, value):
        """A call that changes an object, such as items.append(x)."""
        obj = frame.held.pop(node, None)
        child = frame.children.pop(node, None)
        self._row(frame, node, "C", None, None if child is None else str(child), value)
        if issubclass(type(obj), (list, dict, set, bytearray)) or type(obj).__module__ == "collections":
            number = self.number(obj)
            self.rows.append((next(self.clock), frame.id, frame.step, node, "M", number, method, picture(obj), number))
        return value

    def p(self, frame, node, value):
        """One side of a comparison."""
        self._row(frame, node, "P", None, None, value)
        return value

    def t(self, frame, node, value):
        """The test of an if or while."""
        self._row(frame, node, "T", None, None, value)
        return value

    def l(self, frame, node, statement, iterable):
        """What a for loop runs over."""
        self._row(frame, node, "L", None, str(statement), iterable)
        return iterable

    def y(self, frame, node, value):
        """A generator hands out a value."""
        self._row(frame, node, "Y", None, None, value)
        return value

    def wa(self, frame, node, name):
        """An attribute was set."""
        obj = frame.held.pop(node, None)
        found, value = _stored(obj, name)
        if found:
            self._row(frame, node, "WA", self.number(obj), name, value)

    def ia(self, frame, node, obj):
        """`items += [x]` changes the list itself, which may have other names too."""
        if issubclass(type(obj), (list, dict, set, bytearray)) or type(obj).__module__ == "collections":
            number = self.number(obj)
            self.rows.append((next(self.clock), frame.id, frame.step, node, "M", number, "+=", picture(obj), number))

    def wi(self, frame, node):
        """An item was set."""
        obj = frame.held.pop(node, None)
        key = frame.keys.pop(node, slice(None))
        number = self.number(obj)
        if type(key) is not slice and issubclass(type(obj), (list, dict)):
            try:
                value = list.__getitem__(obj, key) if issubclass(type(obj), list) else dict.__getitem__(obj, key)
            except Exception:
                value = obj
            self._row(frame, node, "WI", number, self._index(obj, key), value)
        else:
            # Part of an array was replaced: treat it as a change of the whole.
            self.rows.append((next(self.clock), frame.id, frame.step, node, "M", number, "[...] =", picture(obj), number))

    def d(self, frame, node):
        """An item was deleted."""
        obj = frame.held.pop(node, None)
        frame.keys.pop(node, None)
        number = self.number(obj)
        self.rows.append((next(self.clock), frame.id, frame.step, node, "M", number, "del", picture(obj), number))

    def em(self, file, name):
        """A module starts."""
        setattr(builtins, name, self._enter(file, 0, sys._getframe(1)))

    def e(self, file, function, names, values):
        """A function is entered."""
        frame = self._enter(file, function, sys._getframe(1))
        if names:
            self.n(frame, function, names, values)
        return frame

    def _enter(self, file, function, caller):
        frame = Frame(next(self.frame_numbers), file, caller.f_code, id(caller))
        parent, node = self._parent(caller, frame.id)
        seq = next(self.clock)
        frame.step = seq
        self.active[id(caller)] = frame
        self.frame_rows.append(
            (
                frame.id,
                file,
                function,
                parent.id if parent else None,
                parent.step if parent else None,
                node,
                seq,
                threading.get_ident(),
            )
        )
        self.rows.append((seq, frame.id, seq, function, "E", None, None, None, None))
        return frame

    def r(self, frame, node, value):
        """A function returns."""
        self._row(frame, node, "R", None, None, value)
        return value

    def x(self, frame, error):
        """An exception leaves a function."""
        if type(error) not in (GeneratorExit, StopIteration):
            line = str(error.__traceback__.tb_lineno) if error.__traceback__ else None
            self._row(frame, None, "X", None, line, error)

    def note_error(self, error):
        """Note where an exception came from in code that is still running, such as a module or a test with subTest."""
        found, trace = [], error.__traceback__
        while trace is not None:
            frame = self.active.get(id(trace.tb_frame))
            if frame and frame.code is trace.tb_frame.f_code:
                found.append((frame, trace.tb_lineno))
            trace = trace.tb_next
        for frame, line in reversed(found):
            self._row(frame, None, "X", None, str(line), error)

    def z(self, frame):
        """The function is over."""
        if self.active.get(frame.python_id) is frame:
            del self.active[frame.python_id]

    # ---- who called? -----------------------------------------------------

    def _parent(self, frame, number):
        """The nearest recorded caller, and the node of the call in it."""
        outer = frame.f_back
        while outer is not None:
            known = self.active.get(id(outer))
            if known is not None and known.code is outer.f_code:
                node = self._call_node(outer, known, frame.f_code.co_name)
                if node:
                    known.children[node] = number
                return known, node
            outer = outer.f_back
        return None, None

    def _call_node(self, outer, known, name):
        code = outer.f_code
        if sys.version_info >= (3, 11):
            positions = self.code_positions.get(code)
            if positions is None:
                positions = self.code_positions[code] = list(code.co_positions())
            try:
                position = positions[outer.f_lasti // 2]
            except IndexError:
                return None
            return self.call_positions.get(known.file, {}).get(position)
        # Older versions only know the line: take the call with the right name.
        calls = self.call_names.get(known.file, {}).get(outer.f_lineno, ())
        for called, node in calls:
            if called == name:
                return node
        return calls[0][1] if len(calls) == 1 else None

    # ---- files and tests -------------------------------------------------

    def file(self, number, path, source, table):
        """A file of the program was rewritten."""
        if sys.version_info >= (3, 11):
            self.call_positions[number] = {tuple(e[2:6]): n for n, e in reversed(list(table["expressions"].items()))}
        else:
            lines = self.call_names[number] = {}
            for node, call in table["calls"].items():
                first, last = table["expressions"][node][2:4]
                for line in range(first, last + 1):
                    lines.setdefault(line, []).append((call["name"], node))
            for node, entry in table["expressions"].items():
                if node not in table["calls"]:
                    lines.setdefault(entry[2], []).append((entry[1].rpartition(".")[2], node))
        with self.lock:
            if not self.stopped:
                self.db.execute("INSERT OR IGNORE INTO files VALUES (?, ?, ?, ?)", (number, path, source, json.dumps(table)))

    def test(self, name, outcome, error, exception, first):
        """A test has finished."""
        number = None if exception is None else self.number(exception)
        if exception is not None:
            self.note_error(exception)
        with self.lock:
            if not self.stopped:
                self.db.execute(
                    "INSERT INTO tests VALUES (?, ?, ?, ?, ?, ?)", (name, outcome, error, number, first, next(self.clock))
                )

    def now(self):
        return next(self.clock)

    # ---- the file --------------------------------------------------------

    def flush(self):
        with self.lock:
            rows, self.rows = self.rows, []
            frames, self.frame_rows = self.frame_rows, []
            if self.stopped or not rows:
                return
            self.db.execute("BEGIN")
            self.db.executemany("INSERT INTO ev VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
            self.db.executemany("INSERT INTO frames VALUES (?, ?, ?, ?, ?, ?, ?, ?)", frames)
            self.last = max(self.last, rows[-1][0])
            # Too long a run: forget the oldest part. Failures are at the end.
            if self.last - self.dropped_before > self.limit * 1.1:
                self.dropped_before = self.last - self.limit
                self.db.execute("DELETE FROM ev WHERE seq < ?", (self.dropped_before,))
            self.db.execute("COMMIT")

    def meta(self, **values):
        with self.lock:
            if not self.stopped:
                for key, value in values.items():
                    self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value)))

    def close(self):
        with self.lock:
            self.flush()
            self.meta(dropped_before=self.dropped_before, rows=self.last)
            self.stopped = True
            self.db.close()

    def _forked(self):
        """A child process must not write to the file of its parent."""
        self.stopped = True
        self.lock = threading.RLock()
        self.rows, self.frame_rows = [], []


def _stored(obj, name):
    """The value of an attribute, without running properties."""
    try:
        attributes = object.__getattribute__(obj, "__dict__")
        if name in attributes:
            return True, attributes[name]
    except (AttributeError, TypeError):
        pass
    for kind in type(obj).__mro__:
        slot = kind.__dict__.get(name)
        if type(slot) is types.MemberDescriptorType:
            try:
                return True, slot.__get__(obj, type(obj))
            except AttributeError:
                return False, None
    return False, None
