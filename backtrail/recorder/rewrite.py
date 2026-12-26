"""Adds recording calls to a Python file, without changing what it does.

`total = self.price * n` becomes, roughly,

    step(...)
    total = attribute(..., "price", hold(..., self).price) * n
    names(..., ("total",), (total,))

Every added call returns the value it was given, so the program computes
exactly what it computed before. Line numbers stay the same, so tracebacks do
too.

Each syntax node gets a number in reading order. All nodes inside node 12 then
have the numbers 12 to `end`, which makes "what did this argument read?" a
simple range check later.
"""

import ast
import gc

RT = "_bt_"  # the recorder, placed in builtins
FRAME = "_bt_f"  # the record of the running function call
# The record of a module can't be one of its globals, because some modules look
# through their own names, or delete them. It is a builtin, with the file's number.
MODULE_FRAME = "_bt_m%d"

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPES = FUNCTIONS + (ast.Lambda, ast.ClassDef, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)

# Methods of built-in containers that change them in place.
MUTATORS = frozenset(
    [
        "append", "appendleft", "extend", "extendleft", "insert", "remove", "pop", "popleft", "popitem", "clear", "sort", "reverse", "rotate", "add",
        "discard", "update", "setdefault", "difference_update", "intersection_update", "symmetric_difference_update", "move_to_end", "subtract",
    ]
)
# Functions that change their first argument in place.
MUTATING_FUNCTIONS = frozenset(["heappush", "heappop", "heapify", "heapreplace", "heappushpop", "shuffle", "insort", "insort_left", "insort_right", "setattr"])

# The same through the class: a dict subclass often calls dict.__setitem__(self, ...).
ITEM_METHODS = {"__getitem__": "i", "__setitem__": "si", "__delitem__": "si"}
CONTAINERS = ("dict", "list", "OrderedDict", "defaultdict", "UserDict")

LEAVE = (ast.Return, ast.Raise, ast.Continue, ast.Break)

# Python uses one object for every "+" or "load" in a file, so they get no number.
SHARED = (ast.expr_context, ast.operator, ast.unaryop, ast.boolop, ast.cmpop)


def rewrite(source, path, file_id):
    """Return (code object, map) for one file. The map describes its nodes."""
    # Thousands of small objects appear at once and none is garbage. Looking for
    # garbage anyway took three quarters of the time.
    collecting = gc.isenabled()
    gc.disable()
    try:
        return _rewrite(source, path, file_id)
    finally:
        if collecting:
            gc.enable()


def _rewrite(source, path, file_id):
    tree = ast.parse(source, path)
    numbered = _Numbers(tree)
    scopes = _Scopes(tree)
    writer = _Writer(source, file_id, numbered, scopes)
    tree = writer.module(tree)
    return compile(tree, path, "exec", dont_inherit=True), writer.map


def _at(node, place):
    """Give a new node the position of an existing one."""
    node.lineno, node.col_offset = place.lineno, place.col_offset
    node.end_lineno, node.end_col_offset = place.end_lineno, place.end_col_offset
    return node


def _tuple(names, place):
    return _at(ast.Tuple(elts=[_at(ast.Name(id=n, ctx=ast.Load()), place) for n in names], ctx=ast.Load()), place)


def _children(node):
    """Like ast.iter_child_nodes, but faster and without the shared nodes."""
    out = []
    for field in node._fields:
        value = getattr(node, field, None)
        if type(value) is list:
            out += [v for v in value if isinstance(v, ast.AST) and not isinstance(v, SHARED)]
        elif isinstance(value, ast.AST) and not isinstance(value, SHARED):
            out.append(value)
    return out


class _Numbers:
    """Numbers all nodes in reading order."""

    def __init__(self, tree):
        self.start, self.end = {}, {}
        self.count = 0
        self._visit(tree)

    def _visit(self, node):
        self.count += 1
        self.start[node] = self.count
        for child in _children(node):
            self._visit(child)
        self.end[node] = self.count


class _Scopes:
    """Finds out which function each variable belongs to."""

    def __init__(self, tree):
        self.bound = {tree: set()}
        self.parent = {tree: None}
        self.declared = {tree: {}}
        self.curious = set()  # functions that would see the added variables, with locals()
        self._body(tree, tree)

    def _body(self, node, scope):
        for child in _children(node):
            self._visit(child, scope)

    def _bind(self, name, scope):
        if name not in self.declared[scope]:
            self.bound[scope].add(name)

    def _visit(self, node, scope):
        if isinstance(node, SCOPES):
            if isinstance(node, FUNCTIONS + (ast.ClassDef,)):
                self._bind(node.name, scope)
            self.bound[node], self.parent[node], self.declared[node] = set(), scope, {}
            if isinstance(node, FUNCTIONS + (ast.Lambda,)):
                for name in parameters(node):
                    self.bound[node].add(name)
            self._body(node, node)
            return
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                self.declared[scope][name] = "global" if isinstance(node, ast.Global) else "nonlocal"
                self.bound[scope].discard(name)
        elif isinstance(node, ast.Name):
            if not isinstance(node.ctx, ast.Load):
                self._bind(node.id, scope)
            return
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            if name in ("locals", "exec", "eval") or name in ("vars", "dir") and not node.args:
                around = scope
                while around is not None:
                    self.curious.add(around)
                    around = self.parent[around]
        elif isinstance(node, ast.NamedExpr):
            home = scope
            while isinstance(home, COMPREHENSIONS):
                home = self.parent[home]
            self._bind(node.target.id, home)
            self._visit(node.value, scope)
            return
        elif isinstance(node, ast.alias):
            self._bind(node.asname or node.name.partition(".")[0], scope)
        elif isinstance(node, ast.ExceptHandler) and node.name or type(node).__name__ in ("MatchAs", "MatchStar") and node.name:
            self._bind(node.name, scope)
        elif type(node).__name__ == "MatchMapping" and node.rest:
            self._bind(node.rest, scope)
        self._body(node, scope)

    def owner(self, name, scope):
        """The scope that holds a variable used in `scope`, or None for a global."""
        first = scope
        while scope is not None:
            if self.declared[scope].get(name) == "global":
                return None
            visible = scope is first or not isinstance(scope, ast.ClassDef)
            if visible and name in self.bound[scope]:
                return None if isinstance(scope, ast.Module) else scope
            scope = self.parent[scope]
        return None


def parameters(function):
    a = function.args
    every = list(getattr(a, "posonlyargs", [])) + a.args + ([a.vararg] if a.vararg else [])
    every += a.kwonlyargs + ([a.kwarg] if a.kwarg else [])
    return [arg.arg for arg in every]


def _bound_names(target):
    """Plain variable names that an assignment target sets."""
    return [n.id for n in ast.walk(target) if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)]


def _pattern_names(pattern):
    names = []
    for node in ast.walk(pattern):
        name = getattr(node, "name", None) or getattr(node, "rest", None)
        if isinstance(name, str):
            names.append(name)
    return names


class _Writer:
    def __init__(self, source, file_id, numbers, scopes):
        self.lines = source.splitlines(True)
        self.file_id = file_id
        self.numbers = numbers
        self.scopes = scopes
        self.scope = None  # the scope being written
        self.home = 0  # number of the function being written, 0 for the module
        self.controls = []  # the if, for, while, ... around the current statement
        self.in_string = 0
        self.class_name = ""
        self.parameters = []  # of the function being written
        self.frame = MODULE_FRAME % file_id
        self.map = {"statements": {}, "expressions": {}, "functions": {}, "calls": {}}

    # ---- helpers ---------------------------------------------------------

    def _call(self, method, *args, at):
        """The syntax tree of _bt_.method(_bt_f, *args)."""
        runtime = _at(ast.Name(id=RT, ctx=ast.Load()), at)
        function = _at(ast.Attribute(value=runtime, attr=method, ctx=ast.Load()), at)
        values = [_at(ast.Name(id=self.frame, ctx=ast.Load()), at)]
        for value in args:
            values.append(value if isinstance(value, ast.AST) else _at(ast.Constant(value=value, kind=None), at))
        return _at(ast.Call(func=function, args=values, keywords=[]), at)

    def _do(self, method, *args, at):
        return _at(ast.Expr(value=self._call(method, *args, at=at)), at)

    def _text(self, node, limit=120):
        """The source text of an expression."""
        if self.in_string:
            # Before Python 3.12, positions inside f-strings were wrong.
            unparse = getattr(ast, "unparse", None)
            return unparse(node)[:limit] if unparse else type(node).__name__
        first, last = node.lineno - 1, node.end_lineno - 1
        if first == last:
            text = self.lines[first].encode()[node.col_offset : node.end_col_offset].decode("utf8", "replace")
        else:
            text = self.lines[first].encode()[node.col_offset :].decode("utf8", "replace")
            text += "".join(self.lines[first + 1 : last])
            text += self.lines[last].encode()[: node.end_col_offset].decode("utf8", "replace")
            text = " ".join(text.split())
        return text if len(text) <= limit else text[: limit - 3] + "..."

    def _expression(self, node):
        """Note an expression in the map and return its number."""
        number = self.numbers.start[node]
        if number not in self.map["expressions"]:
            position = [0, 0, 0, 0] if self.in_string else [node.lineno, node.end_lineno, node.col_offset, node.end_col_offset]
            self.map["expressions"][number] = [self.numbers.end[node], self._text(node)] + position
        return number

    def _loads(self, *roots):
        """Every variable that is read in these expressions, and who owns it."""
        found = []

        def visit(node, scope):
            if isinstance(node, SCOPES):
                scope = node
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                owner = self.scopes.owner(node.id, scope)
                if isinstance(owner, COMPREHENSIONS + (ast.Lambda,)):
                    return  # lives only inside this expression
                if owner is None:
                    place = 0
                elif isinstance(owner, ast.ClassDef):
                    place = -1
                else:
                    place = self.numbers.start[owner]
                found.append([node.id, self.numbers.start[node], place])
                return
            for child in _children(node):
                visit(child, scope)

        for root in roots:
            if root is not None:
                visit(root, self.scope)
        return found

    def _note(self, node, *reads, stores=(), line_end=None):
        """Put a statement in the map."""
        self.map["statements"][self.numbers.start[node]] = {
            "end": self.numbers.end[node],
            "line": node.lineno,
            "last": line_end or node.end_lineno,
            "kind": type(node).__name__,
            "in": self.home,
            "inside": list(self.controls),
            "reads": self._loads(*reads),
            "sets": list(stores),
        }

    # ---- expressions -----------------------------------------------------

    def ex(self, node):
        """Rewrite one expression."""
        if node is None or isinstance(node, (ast.Constant, ast.Name)):
            return node
        method = getattr(self, "_ex_" + type(node).__name__, None)
        if method:
            return method(node)
        for field, value in ast.iter_fields(node):
            if isinstance(value, ast.expr):
                setattr(node, field, self.ex(value))
            elif isinstance(value, list):
                setattr(node, field, [self.ex(v) if isinstance(v, ast.expr) else v for v in value])
            elif isinstance(value, ast.keyword):
                value.value = self.ex(value.value)
        return node

    def _ex_JoinedStr(self, node):
        self.in_string += 1
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                part.value = self.ex(part.value)
        self.in_string -= 1
        return node

    def _ex_TemplateStr(self, node):
        return node

    def _ex_Attribute(self, node):
        if not isinstance(node.ctx, ast.Load):
            node.value = self._call("o", self._expression(node), self.ex(node.value), at=node.value)
            return node
        number = self._expression(node)
        node.value = self._call("o", number, self.ex(node.value), at=node.value)
        return self._call("a", number, self._mangled(node.attr), node, at=node)

    def _ex_Subscript(self, node):
        number = self._expression(node)
        node.value = self._call("o", number, self.ex(node.value), at=node.value)
        index = node.slice
        if type(index).__name__ == "Index":  # Python 3.8
            index.value = self._call("k", number, self.ex(index.value), at=index.value)
        elif isinstance(index, ast.expr) and not isinstance(index, (ast.Slice, ast.Starred)) and not (
            isinstance(index, ast.Tuple) and any(isinstance(e, (ast.Slice, ast.Starred)) for e in index.elts)
        ):
            node.slice = self._call("k", number, self.ex(index), at=index)
        elif isinstance(index, ast.Slice):
            index.lower, index.upper, index.step = self.ex(index.lower), self.ex(index.upper), self.ex(index.step)
        if not isinstance(node.ctx, ast.Load):
            return node
        return self._call("i", number, node, at=node)

    def _ex_Call(self, node):
        number = self._expression(node)
        function = node.func
        name = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
        self.map["calls"][number] = {
            "name": name,
            "args": [
                ["*" if isinstance(a, ast.Starred) else str(i), self.numbers.start[a], self.numbers.end[a], self._text(a)]
                for i, a in enumerate(node.args)
            ]
            + [[k.arg or "**", self.numbers.start[k.value], self.numbers.end[k.value], self._text(k.value)] for k in node.keywords],
        }
        changes = ""
        if isinstance(function, ast.Attribute):
            # Reading a method is not interesting, only the object it is called on.
            function.value = self.ex(function.value)
            if name in MUTATORS:
                changes = name
                function.value = self._call("o", number, function.value, at=function.value)
            elif name in ITEM_METHODS and node.args and not isinstance(node.args[0], ast.Starred):
                method = self._item_call(node, number, name)
                if method:
                    return method
        else:
            node.func = self.ex(function)
        for i, argument in enumerate(node.args):
            node.args[i] = self.ex(argument)
        if name in MUTATING_FUNCTIONS and node.args and not isinstance(node.args[0], ast.Starred):
            changes = name
            node.args[0] = self._call("o", number, node.args[0], at=node.args[0])
        for keyword in node.keywords:
            keyword.value = self.ex(keyword.value)
        if changes:
            return self._call("m", number, changes, node, at=node)
        return self._call("c", number, node, at=node)

    def _item_call(self, node, number, name):
        """dict.__setitem__(self, key, value) and super().__setitem__(key, value)."""
        target = node.func.value
        if isinstance(target, ast.Name) and target.id in CONTAINERS and len(node.args) >= 2:
            owner, key = node.args[0], 1
        elif _is_super(target) and self.parameters:
            owner, key = _at(ast.Name(id=self.parameters[0], ctx=ast.Load()), node), 0
        else:
            return None
        for i, argument in enumerate(node.args):
            node.args[i] = self.ex(argument)
        node.args[key] = self._call("ok", number, owner, node.args[key], at=node.args[key])
        return self._call(ITEM_METHODS[name], number, node, at=node)

    def _ex_NamedExpr(self, node):
        number = self._expression(node)
        name = node.target.id
        node.value = self.ex(node.value)
        return self._call("nw", number, name, node, at=node)

    def _ex_Lambda(self, node):
        node.body = self.ex(node.body)
        return node

    def _comprehension(self, node):
        for generator in node.generators:
            generator.iter = self.ex(generator.iter)
            generator.ifs = [self.ex(c) for c in generator.ifs]
        for field in ("elt", "key", "value"):
            if hasattr(node, field):
                setattr(node, field, self.ex(getattr(node, field)))
        return node

    _ex_ListComp = _ex_SetComp = _ex_DictComp = _ex_GeneratorExp = _comprehension

    def _ex_Yield(self, node):
        if node.value is not None:
            number = self._expression(node.value)
            node.value = self._call("y", number, self.ex(node.value), at=node.value)
        return node

    def _ex_Starred(self, node):
        node.value = self.ex(node.value)
        return node

    def _condition(self, node):
        """Rewrite a test, and keep both sides of each comparison."""
        if isinstance(node, ast.BoolOp):
            node.values = [self._condition(v) for v in node.values]
            return node
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            node.operand = self._condition(node.operand)
            return node
        if isinstance(node, ast.Compare):
            node.left = self._probe(node.left)
            node.comparators = [self._probe(c) for c in node.comparators]
            return node
        return self.ex(node)

    def _probe(self, node):
        if isinstance(node, (ast.BinOp, ast.UnaryOp, ast.IfExp, ast.JoinedStr) + COMPREHENSIONS) and not (
            isinstance(node, ast.UnaryOp) and isinstance(node.operand, ast.Constant)
        ):
            number = self._expression(node)
            return self._call("p", number, self.ex(node), at=node)
        return self.ex(node)

    # ---- statements ------------------------------------------------------

    def module(self, tree):
        self.scope = tree
        self.map["functions"][0] = {"name": "<module>", "line": 1, "params": [], "class": ""}
        body = self.block(tree.body)
        start = 0
        while start < len(body) and (
            isinstance(body[start], ast.ImportFrom)
            and body[start].module == "__future__"
            or start == 0
            and _is_docstring(body[start])
        ):
            start += 1
        first = tree.body[0] if tree.body else ast.Pass(lineno=1, col_offset=0, end_lineno=1, end_col_offset=0)
        enter = self._do("em", self.file_id, self.frame, at=first)
        del enter.value.args[0]
        tree.body = body[:start] + [enter] + body[start:]
        return tree

    def _enter(self, number, names, at):
        """_bt_f = _bt_.e(file, number, names, values)"""
        call = self._call("e", self.file_id, number, tuple(names), _tuple(names, at), at=at)
        del call.args[0]  # there is no record of this call yet
        target = _at(ast.Name(id=FRAME, ctx=ast.Store()), at)
        return _at(ast.Assign(targets=[target], value=call, type_comment=None), at)

    def block(self, statements):
        out = []
        guards = 0
        for node in statements:
            out.extend(self.st(node))
            if isinstance(node, ast.If) and not node.orelse and isinstance(node.body[-1], LEAVE):
                # What follows only runs because this test was false.
                self.controls.append([self.numbers.start[node], "after"])
                guards += 1
        del self.controls[len(self.controls) - guards :]
        return out

    def st(self, node):
        """Rewrite one statement into a list of statements."""
        if isinstance(node, (ast.Global, ast.Nonlocal, ast.Pass)) or _is_docstring(node):
            return [node]
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            return [node]
        method = getattr(self, "_st_" + type(node).__name__, None)
        return method(node) if method else [node]

    def _mangled(self, name):
        """Python stores self.__x of class C as _C__x."""
        if self.class_name and name.startswith("__") and not name.endswith("__"):
            return "_%s%s" % (self.class_name.lstrip("_"), name)
        return name

    def _step(self, node):
        return self._do("s", self.numbers.start[node], at=node)

    def _names(self, node, names, at=None):
        """Record the new values of these variables."""
        names = list(dict.fromkeys(names))
        if not names:
            return []
        out = []
        # Variables declared global or nonlocal belong to somebody else.
        declared = self.scopes.declared[self.scope]
        for method, group in (("n", [n for n in names if n not in declared]), ("g", [n for n in names if n in declared])):
            if group:
                values = _tuple(group, at or node)
                out.append(self._do(method, self.numbers.start[node], tuple(group), values, at=at or node))
        return out

    def _targets(self, targets):
        """Rewrite assignment targets; return the names and the later calls."""
        names, after = [], []

        def visit(target):
            if isinstance(target, ast.Name):
                names.append(target.id)
            elif isinstance(target, ast.Attribute):
                self.ex(target)
                after.append(self._do("wa", self.numbers.start[target], self._mangled(target.attr), at=target))
            elif isinstance(target, ast.Subscript):
                self.ex(target)
                after.append(self._do("wi", self.numbers.start[target], at=target))
            elif isinstance(target, ast.Starred):
                visit(target.value)
            elif isinstance(target, (ast.Tuple, ast.List)):
                for element in target.elts:
                    visit(element)

        for target in targets:
            visit(target)
        return names, after

    def _st_Assign(self, node):
        reads = [node.value] + node.targets
        self._note(node, *reads, stores=[n for t in node.targets for n in _bound_names(t)])
        self._note_pairs(node)
        step = self._step(node)
        node.value = self.ex(node.value)
        names, after = self._targets(node.targets)
        return [step, node] + self._names(node, names) + after

    def _note_pairs(self, node):
        """In `self.a, self.b = a, b`, note which value belongs to which target."""
        if len(node.targets) != 1:
            return
        target, value = node.targets[0], node.value
        if not (isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple) and len(target.elts) == len(value.elts)):
            return
        if any(isinstance(e, ast.Starred) for e in target.elts + value.elts):
            return
        self.map["statements"][self.numbers.start[node]]["pairs"] = [
            [getattr(t, "id", None) or getattr(t, "attr", None), self.numbers.start[v], self.numbers.end[v]]
            for t, v in zip(target.elts, value.elts)
        ]

    def _st_AnnAssign(self, node):
        if node.value is None:
            return [node]
        self._note(node, node.value, node.target, stores=_bound_names(node.target))
        step = self._step(node)
        node.value = self.ex(node.value)
        names, after = self._targets([node.target])
        return [step, node] + self._names(node, names) + after

    def _st_AugAssign(self, node):
        self._note(node, node.value, node.target, stores=_bound_names(node.target))
        if isinstance(node.target, ast.Name):
            owner = self.scopes.owner(node.target.id, self.scope)
            place = 0 if owner is None else -1 if isinstance(owner, ast.ClassDef) else self.numbers.start[owner]
            self.map["statements"][self.numbers.start[node]]["reads"].append(
                [node.target.id, self.numbers.start[node.target], place]
            )
        step = self._step(node)
        node.value = self.ex(node.value)
        names, after = self._targets([node.target])
        if isinstance(node.target, ast.Attribute):
            # `a.x += 1` also reads a.x, so note the old value first.
            node.target.value.func.attr = "oa"
            node.target.value.args.append(_at(ast.Constant(value=self._mangled(node.target.attr), kind=None), node))
        elif isinstance(node.target, ast.Subscript) and _is_call(node.target.slice, "k"):
            index = node.target.slice
            getattr(index, "value", index).func.attr = "ki"  # Python 3.8 wraps the index once more
        elif isinstance(node.target, ast.Name):
            number = self._expression(node.target)
            after.append(self._do("ia", number, _at(ast.Name(id=node.target.id, ctx=ast.Load()), node), at=node))
        return [step, node] + self._names(node, names) + after

    def _st_Expr(self, node):
        self._note(node, node.value)
        step = self._step(node)
        node.value = self.ex(node.value)
        return [step, node]

    def _st_Return(self, node):
        self._note(node, node.value)
        step = self._step(node)
        value = self.ex(node.value) or _at(ast.Constant(value=None, kind=None), node)
        node.value = self._call("r", self.numbers.start[node], value, at=value)
        return [step, node]

    def _st_Raise(self, node):
        self._note(node, node.exc, node.cause)
        step = self._step(node)
        node.exc, node.cause = self.ex(node.exc), self.ex(node.cause)
        return [step, node]

    def _st_Assert(self, node):
        self._note(node, node.test)
        step = self._step(node)
        node.test = self._condition(node.test)
        return [step, node]

    def _st_Delete(self, node):
        self._note(node, *node.targets)
        step = self._step(node)
        after = []
        for target in node.targets:
            if isinstance(target, ast.Subscript):
                self.ex(target)
                after.append(self._do("d", self.numbers.start[target], at=target))
        return [step, node] + after

    def _st_Break(self, node):
        self._note(node)
        return [self._step(node), node]

    _st_Continue = _st_Break

    def _st_Import(self, node):
        names = [a.asname or a.name.partition(".")[0] for a in node.names if a.name != "*"]
        self._note(node, stores=names)
        if isinstance(node, ast.ImportFrom):
            self.map["statements"][self.numbers.start[node]]["from"] = {
                (a.asname or a.name): a.name for a in node.names if a.name != "*"
            }
        return [self._step(node), node] + self._names(node, names)

    _st_ImportFrom = _st_Import

    def _st_If(self, node):
        number = self.numbers.start[node]
        self._note(node, node.test, line_end=node.test.end_lineno)
        step = self._step(node)
        node.test = self._call("t", number, self._condition(node.test), at=node.test)
        self.controls.append([number, "body"])
        node.body = self.block(node.body)
        self.controls[-1] = [number, "else"]
        node.orelse = self.block(node.orelse)
        self.controls.pop()
        return [step, node]

    def _st_While(self, node):
        number = self.numbers.start[node]
        self._note(node, node.test, line_end=node.test.end_lineno)
        # The step is part of the test, because the test runs once per round.
        test = self._call("t", number, self._condition(node.test), at=node.test)
        node.test = _at(ast.BoolOp(op=ast.Or(), values=[self._call("s", number, at=node.test), test]), node.test)
        self.controls.append([number, "body"])
        node.body = self.block(node.body)
        self.controls[-1] = [number, "else"]
        node.orelse = self.block(node.orelse)
        self.controls.pop()
        return [node]

    def _st_For(self, node):
        number = self.numbers.start[node]
        self._note(node, node.iter, stores=_bound_names(node.target), line_end=node.iter.end_lineno)
        step = self._step(node)
        node.iter = self._call("l", self._expression(node.iter), number, self.ex(node.iter), at=node.iter)
        names, after = self._targets([node.target])
        self.controls.append([number, "body"])
        body = self.block(node.body)
        # Each round is a step of its own: "for" gives the variable a new value.
        node.body = [self._do("s", number, at=node)] + self._names(node, names, at=node) + after + body
        self.controls[-1] = [number, "else"]
        node.orelse = self.block(node.orelse)
        self.controls.pop()
        return [step, node]

    _st_AsyncFor = _st_For

    def _st_With(self, node):
        number = self.numbers.start[node]
        names, after = [], []
        targets = [i.optional_vars for i in node.items if i.optional_vars is not None]
        self._note(
            node,
            *[i.context_expr for i in node.items],
            stores=[n for t in targets for n in _bound_names(t)],
            line_end=node.items[-1].context_expr.end_lineno
        )
        step = self._step(node)
        for item in node.items:
            item.context_expr = self.ex(item.context_expr)
        names, after = self._targets(targets)
        self.controls.append([number, "body"])
        node.body = self._names(node, names) + after + self.block(node.body)
        self.controls.pop()
        return [step, node]

    _st_AsyncWith = _st_With

    def _st_Try(self, node):
        node.body = self.block(node.body)
        for handler in node.handlers:
            number = self.numbers.start[handler]
            self._note(handler, handler.type, stores=[handler.name] if handler.name else [], line_end=handler.lineno)
            self.controls.append([number, "body"])
            body = self.block(handler.body)
            self.controls.pop()
            handler.body = [self._do("s", number, at=handler)]
            handler.body += self._names(handler, [handler.name] if handler.name else []) + body
        node.orelse = self.block(node.orelse)
        node.finalbody = self.block(node.finalbody)
        return [node]

    _st_TryStar = _st_Try

    def _st_Match(self, node):
        number = self.numbers.start[node]
        self._note(node, node.subject, line_end=node.subject.end_lineno)
        step = self._step(node)
        node.subject = self._call("p", self._expression(node.subject), self.ex(node.subject), at=node.subject)
        for case in node.cases:
            names = _pattern_names(case.pattern)
            if case.guard is not None:
                case.guard = self.ex(case.guard)
            self.controls.append([number, "body"])
            case.body = self._names(node, names, at=case.body[0]) + self.block(case.body)
            self.controls.pop()
        return [step, node]

    def _st_ClassDef(self, node):
        self._note(node, *node.bases, stores=[node.name], line_end=node.lineno)
        step = self._step(node)
        outer = self.scope, self.controls, self.class_name
        self.scope, self.controls, self.class_name = node, [], node.name
        node.body = self.block(node.body)
        self.scope, self.controls, self.class_name = outer
        return [node, step] + self._names(node, [node.name])

    def _st_FunctionDef(self, node):
        self._note(node, stores=[node.name], line_end=node.body[0].lineno - 1 if node.body[0].lineno > node.lineno else node.lineno)
        step = self._step(node)
        outer = self.scope, self.controls, self.home, self.parameters, self.frame
        number = self.numbers.start[node]
        names = parameters(node)
        inside = outer[0].name if isinstance(outer[0], ast.ClassDef) else ""
        self.map["functions"][number] = {
            "name": (inside + "." if inside else "") + node.name,
            "line": node.lineno,
            "last": node.end_lineno,
            "params": names,
            "class": inside,
        }
        if node not in self.scopes.curious:
            self.scope, self.controls, self.home, self.parameters, self.frame = node, [], number, names, FRAME
            head = 1 if _is_docstring(node.body[0]) else 0
            while head < len(node.body) and isinstance(node.body[head], (ast.Global, ast.Nonlocal)):
                head += 1
            at = node.body[min(head, len(node.body) - 1)]
            body = self.block(node.body[head:]) or [_at(ast.Pass(), at)]
            node.body = node.body[:head] + [self._enter(number, names, node), self._guard(body, at)]
        self.scope, self.controls, self.home, self.parameters, self.frame = outer
        # The name may be mangled (def __x) or replaced by a decorator; both are fine.
        return [step, node] + ([] if isinstance(self.scope, ast.ClassDef) else self._names(node, [node.name]))

    _st_AsyncFunctionDef = _st_FunctionDef

    def _guard(self, body, at):
        """try: body / except: record it, raise again / finally: leave the frame."""
        name = "_bt_x"
        handler = ast.ExceptHandler(
            type=_at(ast.Name(id="BaseException", ctx=ast.Load()), at),
            name=name,
            body=[
                self._do("x", _at(ast.Name(id=name, ctx=ast.Load()), at), at=at),
                _at(ast.Raise(exc=None, cause=None), at),
            ],
        )
        return _at(ast.Try(body=body, handlers=[_at(handler, at)], orelse=[], finalbody=[self._do("z", at=at)]), at)


def _is_call(node, method):
    node = getattr(node, "value", node) if type(node).__name__ == "Index" else node
    return isinstance(node, ast.Call) and getattr(node.func, "attr", "") == method


def _is_super(node):
    """super(), also after it was wrapped."""
    if _is_call(node, "c"):
        node = node.args[-1]
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "super"


def _is_docstring(node):
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
