"""Syntax that needs Python 3.12: match, except*, type parameters, nested f-strings."""


def area(shape):
    match shape:
        case {"kind": "circle", "r": r, **rest} if r > 0:
            return "circle", r, rest
        case [w, h, *more]:
            return "box", w * h, more
        case int() | float() as number:
            return "number", number
        case None:
            return "none"
        case _:
            return "other", shape


print([area(s) for s in ({"kind": "circle", "r": 2, "x": 1}, [2, 3, 4], 5.5, None, "text")])


def first[T](items: list[T]) -> T:
    return items[0]


type Pair[A] = tuple[A, A]


class Box[T]:
    def __init__(self, item: T):
        self.item = item


print(first([1]), Pair.__name__, Box(3).item)
try:
    raise ExceptionGroup("many", [ValueError(1), TypeError(2)])
except* ValueError as group:
    print("values", group.exceptions)
except* TypeError as group:
    print("types", group.exceptions)
words = {"a": ["x", "y"]}
print(f"{", ".join(f"{word!r:>4}" for word in words["a"])} {words["a"][0]}")
