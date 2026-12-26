"""Uses most of Python's syntax and prints what comes out.

It runs once normally and once recorded. Both must print the same.
"""

import asyncio
import collections
import contextlib
import dataclasses
import enum
import inspect
import sys
import threading
import traceback

COUNT = 0


def show(*values):
    print(*values, sep=" | ")


# ---- assignments
a, (b, *c), d = 1, (2, 3, 4), 5
x = y = [0, 0, 0]
x[0], x[-1] = x[1] + 1, len(y)
x[1:2] = [7, 8]
x[0] += 10
table = {"k": {"n": 1}}
table["k"]["n"] += 1
table["k"]["n"] <<= 3
del x[1], table["k"]["n"]
n: int = 3
unset: int
show(a, b, c, d, x, y, table, n, "unset" in globals())


# ---- functions, closures, generators
def outer(start, /, *rest, step=1, **more):
    """Docstring stays."""
    total = start

    def add(k=step):
        nonlocal total
        global COUNT
        COUNT += 1
        total += k
        return total

    def numbers():
        got = yield total
        while got:
            got = yield got * 2
        return "end"

    g = numbers()
    show(next(g), g.send(4), add(), add(5), rest, sorted(more.items()))
    try:
        g.send(None)
    except StopIteration as stop:
        show("returned", stop.value)
    return add


show(outer.__doc__, outer(10, 11, 12, step=2, z=1, y=2)(), COUNT)
show([f(3) for f in [lambda v, k=k: v * k for k in range(3)]], (lambda *q: sum(q))(1, 2))


def chain():
    yield from (i for i in range(3) if i != 1)
    try:
        yield "last"
    finally:
        show("closed")


for item in chain():
    if item == "last":
        break
else:
    show("never")
del item


# ---- classes
class Meta(type):
    def __new__(mcs, name, bases, space, **options):
        show("class", name, sorted(k for k in space if not k.startswith("__")), options)
        return super().__new__(mcs, name, bases, space)


class Base(metaclass=Meta, flag=True):
    kind = "base"
    names = [str(i) for i in range(len(kind))]
    __slots__ = ("value", "__hidden")

    def __init__(self, value):
        self.value = value
        self.__hidden = value * 2

    @property
    def hidden(self):
        return self.__hidden

    @classmethod
    def make(cls, *args):
        return cls(*args)

    def __repr__(self):
        show("repr was called")
        return "Base!"


class Child(Base):
    def __init__(self, value):
        super().__init__(value)
        self.value += 1
        self.extra: list = [value]

    @staticmethod
    def double(k):
        return k * 2

    def __getitem__(self, key):
        return self.extra[key]

    def __enter__(self):
        return self

    def __exit__(self, *info):
        show("exit", info[0])
        return info[0] is KeyError


child = Child.make(4)
show(child.value, child.hidden, child[0], child[-1:], Child.double(3), Base.names)
with child as same, contextlib.suppress(ZeroDivisionError):
    show(same is child)
    raise KeyError("swallowed")


class Quiet(dict):
    def __getitem__(self, key):
        return dict.__getitem__(self, key) + 1

    def __setitem__(self, key, value):
        super().__setitem__(key, value * 2)


quiet = Quiet()
quiet["a"] = 5
quiet["a"] += 1
show(quiet["a"], dict(quiet))


@dataclasses.dataclass
class Point:
    x: int
    y: int = 0
    tags: list = dataclasses.field(default_factory=list)


class Colour(enum.Enum):
    RED = 1
    BLUE = RED + 1


show(Point(1), Point(1) == Point(1, 0), Colour.BLUE, Colour(1).name)


class Lazy:
    """Wakes up when anybody asks for an attribute, like Django's lazy objects."""

    def __getattribute__(self, name):
        show("asked for", name)
        return object.__getattribute__(self, name)

    def __eq__(self, other):
        show("compared")
        return True

    def __len__(self):
        show("measured")
        return 1

    def __bool__(self):
        show("tested")
        return False

    def __hash__(self):
        show("hashed")
        return 1


lazy = Lazy()
keep = [lazy]
held = lazy
if held:
    show("no")


class Module(type(sys)):
    """A module that prints when it is asked for something, like pytest had one."""

    def __getattr__(self, name):
        show("module asked for", name)


module = Module("fake")
held = module
fields = [module, {"m": module}]


def passes(thing):
    return thing


keep.append(passes(lazy))


# ---- errors
def fail(depth):
    try:
        if depth:
            return fail(depth - 1)
        raise ValueError("deep")
    finally:
        COUNT


try:
    fail(2)
except (ValueError, TypeError) as error:
    show(type(error).__name__, [line.lineno for line in traceback.extract_tb(error.__traceback__)])
    show(str(error), error.__context__)
show("error" in globals())
try:
    try:
        1 / 0
    except ZeroDivisionError as inner:
        raise RuntimeError("outer") from inner
except RuntimeError as problem:
    show(repr(problem.__cause__))
else:
    show("no")
finally:
    show("finally")


# ---- what a program can see of itself
def curious(p, q=2):
    r = p + q
    return sorted(locals()), sorted(vars())


def caller():
    return sys._getframe(1).f_code.co_name


def asks():
    return caller(), len(inspect.stack()) > 1


show(curious(1), asks(), inspect.signature(outer), inspect.getsource(passes).strip())
show(eval("a + 1"), [n for n in dir() if n.startswith("_bt")])


# ---- expressions
if (size := len(c)) > 1 and not size > 5:
    show(size, [last := i for i in range(3)], last)
width = 6
show(f"{a:>{width}}{b!r} {c[0]:03d} {table['k']} {'nested ' + f'{d}'}", "%s" % (a,), 1 < b < 3, a if d else b)
show({k: v for k, v in zip("ab", range(2))}, {i % 2 for i in range(5)}, *range(2), **{})
count = 0
while count < 5:
    count += 1
    if count == 2:
        continue
    if count == 4:
        break
else:
    show("no")
show(count, [[r * s for s in range(2)] for r in range(2)], (1, *c, *[9]))
queue = collections.deque([1, 2], maxlen=2)
queue.append(3)
queue.rotate(1)
numbers = [3, 1, 2]
numbers.sort(key=lambda v: -v)
numbers.insert(0, numbers.pop())
show(queue, numbers, sorted(numbers, key=lambda v: v % 2))


# ---- async and threads
async def ticks(count):
    for i in range(count):
        await asyncio.sleep(0)
        yield i


async def work(name):
    got = [i async for i in ticks(2)]
    async for i in ticks(1):
        got.append(i)
    async with contextlib.AsyncExitStack() as stack:
        got.append(type(stack).__name__)
    return name, got


async def everything():
    return await asyncio.gather(work("one"), work("two"))


show(asyncio.run(everything()))
results = []
count = 7
threads = [threading.Thread(target=lambda k=k: results.append(k * k)) for k in range(4)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
show(sorted(results))
# Some modules tidy up their own names.
for word in sorted(locals()):
    if word.startswith("nu"):
        del locals()[word]
show("numbers" in globals())
sys.exit(3)
