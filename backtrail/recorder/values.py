"""Short, safe pictures of values.

A value is described without ever running the program's own code: no custom
__repr__, no properties, no __len__. A debugger that changes the program it
watches would be useless. Even isinstance() is avoided, because it may ask the
value for its __class__, and lazy objects such as Django's then come to life.
"""

import types

MAX_TEXT = 160
MAX_ITEMS = 6
MAX_ATTRS = 6
MAX_DEPTH = 2

# Values that can never change, so a picture of them stays true for ever.
ATOMS = frozenset(
    [int, float, complex, bool, type(None), str, bytes, type(Ellipsis), type(NotImplemented)]
)

# Standard-library types whose own repr is short and has no side effects.
TRUSTED = frozenset(
    [
        ("decimal", "Decimal"),
        ("fractions", "Fraction"),
        ("datetime", "date"),
        ("datetime", "datetime"),
        ("datetime", "time"),
        ("datetime", "timedelta"),
        ("datetime", "timezone"),
        ("uuid", "UUID"),
        ("pathlib", "PosixPath"),
        ("pathlib", "WindowsPath"),
        ("pathlib", "PurePosixPath"),
        ("pathlib._local", "PosixPath"),
        ("re", "Pattern"),
        ("builtins", "range"),
        ("builtins", "slice"),
        ("collections", "Counter"),
    ]
)

FUNCTIONS = (
    types.FunctionType,
    types.BuiltinFunctionType,
    types.MethodType,
    types.MethodDescriptorType,
    types.WrapperDescriptorType,
)


# Fetched from the built-in types themselves, past anything a class overrides.
CLASS_NAME = type.__dict__["__name__"].__get__
ARGUMENTS = BaseException.__dict__["args"].__get__


def shorten(text, limit=MAX_TEXT):
    if len(text) <= limit:
        return text
    return text[: limit - 16] + "... (%d chars)" % len(text)


def picture(value, depth=0):
    """Describe a value in at most about 160 characters."""
    try:
        return shorten(_picture(value, depth))
    except Exception:
        # For example a dict that another thread is changing right now.
        return "<%s>" % type(value).__name__


def _picture(value, depth):
    kind = type(value)
    if kind is str:
        if len(value) > MAX_TEXT:
            return "%s... (%d chars)" % (repr(value[: MAX_TEXT - 40]), len(value))
        return repr(value)
    if kind is int:
        if value.bit_length() > 512:
            return "<int with %d bits>" % value.bit_length()
        return repr(value)
    if kind in ATOMS:
        if kind is bytes and len(value) > 60:
            return "%r... (%d bytes)" % (value[:60], len(value))
        return repr(value)

    if issubclass(kind, type):
        return "<class %s>" % CLASS_NAME(value)
    if issubclass(kind, FUNCTIONS):
        return "<function %s>" % getattr(value, "__qualname__", "?")
    if issubclass(kind, types.ModuleType):
        return "<module %s>" % object.__getattribute__(value, "__dict__").get("__name__")
    if issubclass(kind, BaseException):
        return "%s(%s)" % (kind.__name__, ", ".join(_picture(a, depth + 1) for a in ARGUMENTS(value)[:3]))
    if (kind.__module__, kind.__name__) in TRUSTED:
        return repr(value)
    if kind.__module__.partition(".")[0] in ("numpy", "pandas"):
        return _array(value, kind)

    if issubclass(kind, dict):
        return _dict(value, kind, depth)
    for base, left, right in ((list, "[", "]"), (tuple, "(", ")"), (set, "{", "}"), (frozenset, "{", "}")):
        if issubclass(kind, base):
            return _sequence(value, kind, base, left, right, depth)
    if issubclass(kind, (int, float, str)):
        name = _enum_name(value, kind)
        if name:
            return name
        base = int if issubclass(kind, int) else float if issubclass(kind, float) else str
        return "%s(%s)" % (kind.__name__, base.__repr__(value))
    return _object(value, kind, depth)


def _dict(value, kind, depth):
    size = dict.__len__(value)
    if depth >= MAX_DEPTH and size:
        body = "{...%d}" % size
    else:
        parts = []
        for key in dict.__iter__(value):
            if len(parts) == MAX_ITEMS:
                parts.append("...%d more" % (size - MAX_ITEMS))
                break
            parts.append("%s: %s" % (_picture(key, depth + 1), _picture(dict.__getitem__(value, key), depth + 1)))
        body = "{%s}" % ", ".join(parts)
    return body if kind is dict else "%s(%s)" % (kind.__name__, body)


def _sequence(value, kind, base, left, right, depth):
    size = base.__len__(value)
    if depth >= MAX_DEPTH and size:
        body = "%s...%d%s" % (left, size, right)
    elif not size and base in (set, frozenset):
        body = "set()"
    else:
        parts = []
        for item in base.__iter__(value):
            if len(parts) == MAX_ITEMS:
                parts.append("...%d more" % (size - MAX_ITEMS))
                break
            parts.append(_picture(item, depth + 1))
        comma = "," if base is tuple and size == 1 else ""
        body = left + ", ".join(parts) + comma + right
    return body if kind is base else "%s(%s)" % (kind.__name__, body)


def _enum_name(value, kind):
    try:
        name = object.__getattribute__(value, "__dict__").get("_name_")
    except AttributeError:
        return None
    return "%s.%s" % (kind.__name__, name) if type(name) is str else None


def _object(value, kind, depth):
    name = _enum_name(value, kind)
    if name:
        return name
    try:
        attributes = object.__getattribute__(value, "__dict__")
    except AttributeError:
        attributes = {}
    if type(attributes) is not dict or depth >= MAX_DEPTH or not attributes:
        return "<%s>" % kind.__name__
    parts = []
    for key in list(attributes):
        if len(parts) == MAX_ATTRS:
            parts.append("...")
            break
        parts.append("%s=%s" % (key, _picture(attributes[key], depth + 1)))
    return "<%s %s>" % (kind.__name__, " ".join(parts))


def _array(value, kind):
    """numpy and pandas: their own code is trusted, but only asked for little."""
    shape = getattr(value, "shape", None)
    if shape is None or shape == ():
        return "%s(%s)" % (kind.__name__, shorten(str(value), 60))
    dtype = getattr(value, "dtype", "")
    if kind.__name__ == "ndarray":
        first = " ".join(_picture(x, MAX_DEPTH) for x in value.ravel()[:MAX_ITEMS].tolist())
        return "ndarray(shape=%s, %s) [%s%s]" % (shape, dtype, first, " ..." if value.size > MAX_ITEMS else "")
    return "%s(shape=%s) %s" % (kind.__name__, shape, dtype)
