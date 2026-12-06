"""A tiny FEEL subset (esdm-extensions proposal 0002) for command guards.

Supports comparisons (`= != < <= > >=`), `and`/`or`/`not(...)`, membership
(`x in [a, b]`), parentheses, literals, field identifiers, and niladic
`today()`/`now()`. Ported from the sibling generators' `feel/` package:
lex -> recursive-descent parse -> validate (bind identifiers) -> compile to a
Python boolean expression. Precedence: or < and < comparison < primary.
"""

from __future__ import annotations

import re
from typing import Callable

_TOKEN = re.compile(
    r"""(?P<ws>\s+)
      | (?P<num>\d+(?:\.\d+)?)
      | (?P<str>"[^"]*")
      | (?P<range>\.\.)
      | (?P<dot>\.)
      | (?P<op><=|>=|!=|=|<|>|[-+*/])
      | (?P<punc>[()\[\],{}:])
      | (?P<name>[A-Za-z_][A-Za-z0-9_]*)
    """,
    re.VERBOSE,
)

_KEYWORDS = {"and", "or", "not", "in", "between", "if", "then", "else", "every", "some", "satisfies", "true", "false", "null", "today", "now"}
_FUNCTIONS = {"date", "duration", "contains", "count", "sum"}
_COMPARISONS = {"=", "!=", "<", "<=", ">", ">="}
_NEGATED = {"=": "!=", "!=": "="}
_IDENTITY = {"==": "is", "!=": "is not"}
_SINGLETONS = {"null", "bool"}


def _range(value: dict, low: dict, high: dict) -> dict:
    return {
        "t": "and",
        "l": {"t": "bin", "op": ">=", "l": value, "r": low},
        "r": {"t": "bin", "op": "<=", "l": value, "r": high},
    }


class FeelError(ValueError):
    pass


def tokenize(source: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(source):
        match = _TOKEN.match(source, pos)
        if match is None:
            raise FeelError(f"unexpected character at {pos}: {source[pos:pos + 10]!r}")
        pos = match.end()
        kind = match.lastgroup
        if kind == "ws":
            continue
        value = match.group()
        if kind == "name" and value in _KEYWORDS:
            tokens.append(("kw", value))
        else:
            tokens.append((kind, value))
    tokens.append(("eof", ""))
    return tokens


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.tokens = tokens
        self.i = 0

    def _peek(self) -> tuple[str, str]:
        return self.tokens[self.i]

    def _next(self) -> tuple[str, str]:
        token = self.tokens[self.i]
        self.i += 1
        return token

    def _expect(self, value: str) -> None:
        kind, got = self._next()
        if got != value:
            raise FeelError(f"expected {value!r}, got {got!r}")

    def parse(self) -> dict:
        node = self._or()
        if self._peek()[0] != "eof":
            raise FeelError(f"trailing tokens: {self._peek()[1]!r}")
        return node

    def _or(self) -> dict:
        # `every x in xs satisfies p` and its `some` twin bind the variable for the predicate only.
        if self._peek() in (("kw", "every"), ("kw", "some")):
            every = self._next()[1] == "every"
            variable = self._next()[1]
            if self._peek() != ("kw", "in"):
                raise FeelError('expected "in" in a quantified expression')
            self._next()
            collection = self._postfix()
            if self._peek() != ("kw", "satisfies"):
                raise FeelError('expected "satisfies" in a quantified expression')
            self._next()
            return {"t": "quant", "every": every, "variable": variable,
                    "collection": collection, "predicate": self._or()}

        # `if` sits at the lowest precedence, so its branches are whole expressions and it needs
        # no parentheses to hold them.
        if self._peek() == ("kw", "if"):
            self._next()
            condition = self._or()
            if self._peek() != ("kw", "then"):
                raise FeelError('expected "then" in a conditional')
            self._next()
            when_true = self._or()
            if self._peek() != ("kw", "else"):
                raise FeelError('expected "else" in a conditional')
            self._next()
            return {"t": "cond", "c": condition, "a": when_true, "b": self._or()}

        node = self._and()
        while self._peek() == ("kw", "or"):
            self._next()
            node = {"t": "or", "l": node, "r": self._and()}
        return node

    def _and(self) -> dict:
        node = self._comparison()
        while self._peek() == ("kw", "and"):
            self._next()
            node = {"t": "and", "l": node, "r": self._comparison()}
        return node

    def _comparison(self) -> dict:
        node = self._additive()
        kind, value = self._peek()
        if kind == "op" and value in _COMPARISONS:
            self._next()
            return {"t": "bin", "op": value, "l": node, "r": self._additive()}
        if (kind, value) == ("kw", "in"):
            self._next()
            return self._membership(node)
        # `x between a and b` is sugar for two comparisons; desugaring here keeps every
        # compiler in the family unaware that it exists.
        if (kind, value) == ("kw", "between"):
            self._next()
            low = self._additive()
            if self._peek() != ("kw", "and"):
                raise FeelError('expected "and" in a between expression')
            self._next()
            return _range(node, low, self._additive())
        return node

    def _additive(self) -> dict:
        """Left-associative, and binding tighter than any comparison."""
        node = self._multiplicative()
        while self._peek() in (("op", "+"), ("op", "-")):
            op = self._next()[1]
            node = {"t": "bin", "op": op, "l": node, "r": self._multiplicative()}
        return node

    def _multiplicative(self) -> dict:
        """Binds tighter than + and -."""
        node = self._postfix()
        while self._peek() in (("op", "*"), ("op", "/")):
            op = self._next()[1]
            node = {"t": "bin", "op": op, "l": node, "r": self._postfix()}
        return node

    def _postfix(self) -> dict:
        """`a.b` binds tighter than any operator."""
        node = self._primary()
        while self._peek() in (("dot", "."), ("punc", "[")):
            if self._next()[1] == "[":
                # a list filter (0007): `events[type = "removed"]`
                condition = self._or()
                self._expect("]")
                node = {"t": "filter", "target": node, "cond": condition}
                continue
            _, prop = self._next()
            node = {"t": "path", "target": node, "property": prop}
        return node

    def _two_word_function(self, kind: str, value: str) -> str | None:
        """The function name if this token (plus maybe the next) starts a supported call."""
        if kind == "name" and value in ("starts", "ends", "list"):
            second = "contains" if value == "list" else "with"
            following = self.tokens[self.i : self.i + 2]
            if len(following) == 2 and following[0][1].lower() == second and following[1][1] == "(":
                return f"{value} {second}"
        if value in _FUNCTIONS and self._peek() == ("punc", "("):
            return value
        return None

    def _arguments(self) -> list[dict]:
        self._expect("(")
        args: list[dict] = []
        if self._peek() != ("punc", ")"):
            args.append(self._or())
            while self._peek() == ("punc", ","):
                self._next()
                args.append(self._or())
        self._expect(")")
        return args

    def _context(self) -> dict:
        """A FEEL context literal `{ key: expr, "kebab-key": expr }` (0005, 0006)."""
        entries: list[tuple[str, dict]] = []
        while self._peek() != ("punc", "}"):
            kind, key = self._next()
            if kind == "str":
                key = key[1:-1]
            elif kind not in ("name", "kw"):
                raise FeelError(f"a context key must be a name or a string, got {key!r}")
            if any(existing == key for existing, _ in entries):
                raise FeelError(f'context assigns "{key}" twice')
            self._expect(":")
            entries.append((key, self._or()))
            if self._peek() == ("punc", ","):
                self._next()
            elif self._peek() != ("punc", "}"):
                raise FeelError(f"expected ',' or '}}' in a context, got {self._peek()[1]!r}")
        self._expect("}")
        return {"t": "ctx", "entries": entries}

    def _membership(self, node: dict) -> dict:
        """`x in [a, b]` stays a membership test; `x in [1..10]` desugars to a range."""
        self._expect("[")
        first = self._primary()
        if self._peek() == ("range", ".."):
            self._next()
            high = self._primary()
            self._expect("]")
            return _range(node, first, high)
        items = [first]
        while self._peek() == ("punc", ","):
            self._next()
            items.append(self._primary())
        self._expect("]")
        return {"t": "in", "e": node, "list": items}

    def _primary(self) -> dict:
        if self._peek() == ("op", "-"):
            self._next()
            kind, value = self._peek()
            if kind == "num":
                self._next()
                return {"t": "num", "v": -(float(value) if "." in value else int(value))}
            return {"t": "neg", "e": self._primary()}

        kind, value = self._next()
        if (kind, value) == ("punc", "("):
            node = self._or()
            self._expect(")")
            return node
        if (kind, value) == ("punc", "{"):
            return self._context()
        if (kind, value) == ("kw", "not"):
            self._expect("(")
            node = self._or()
            self._expect(")")
            return {"t": "not", "e": node}
        if (kind, value) in (("kw", "today"), ("kw", "now")):
            self._expect("(")
            self._expect(")")
            return {"t": "call", "fn": value, "args": []}
        # FEEL spells some function names with a space, so the name is up to two tokens.
        function = self._two_word_function(kind, value)
        if function is not None:
            if " " in function:
                self._next()
            return {"t": "call", "fn": function, "args": self._arguments()}
        if (kind, value) == ("kw", "null"):
            # without this, `null` lexes as a name and binds as an unknown field
            return {"t": "null"}
        if (kind, value) == ("kw", "true"):
            return {"t": "bool", "v": True}
        if (kind, value) == ("kw", "false"):
            return {"t": "bool", "v": False}
        if kind == "num":
            return {"t": "num", "v": float(value) if "." in value else int(value)}
        if kind == "str":
            return {"t": "str", "v": value[1:-1]}
        if kind == "name":
            return {"t": "id", "name": value}
        raise FeelError(f"unexpected token {value!r}")


def parse(source: str) -> dict:
    return _Parser(tokenize(source)).parse()


def identifiers(node: dict) -> list[str]:
    found: list[str] = []

    def walk(n: dict) -> None:
        t = n["t"]
        if t == "id":
            found.append(n["name"])
        elif t in ("or", "and"):
            walk(n["l"]); walk(n["r"])
        elif t == "bin":
            walk(n["l"]); walk(n["r"])
        elif t in ("not", "neg"):
            walk(n["e"])
        elif t == "cond":
            walk(n["c"]); walk(n["a"]); walk(n["b"])
        elif t == "call":
            for argument in n.get("args", []):
                walk(argument)
        elif t == "path":
            walk(n["target"])
        elif t == "quant":
            walk(n["collection"])
        elif t == "filter":
            # names inside the condition may be the item's own entries
            walk(n["target"])
        elif t == "ctx":
            for _, value in n["entries"]:
                walk(value)
        elif t == "in":
            walk(n["e"])
            for item in n["list"]:
                walk(item)

    walk(node)
    return found


_ARITY = {"today": 0, "now": 0, "date": 1, "duration": 1, "starts with": 2, "ends with": 2,
          "contains": 2, "count": 1, "sum": 1, "list contains": 2}


def _children(node: dict):
    """Every FEEL node directly under `node`, whatever its kind (contexts and filters too)."""
    for value in node.values():
        if isinstance(value, dict) and "t" in value:
            yield value
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, dict) and "t" in item:
                    yield item
                elif isinstance(item, (list, tuple)):  # a context's (name, value) entries
                    yield from (v for v in item if isinstance(v, dict) and "t" in v)


def _calls(node: dict, errors: list[str]) -> None:
    if node.get("t") == "call":
        arity = _ARITY.get(node["fn"])
        if arity is None:
            errors.append(f'unknown function "{node["fn"]}"')
        elif arity != len(node.get("args", [])):
            plural = "" if arity == 1 else "s"
            errors.append(f'{node["fn"]} takes {arity} argument{plural}, got {len(node.get("args", []))}')
    for child in _children(node):
        _calls(child, errors)


def type_errors(node: dict, field_types: dict[str, str] | None = None) -> list[str]:
    """The 0002 gates that need no binder: known functions and their arity, arithmetic on declared
    types (keys `name` or `root.name`), division by a literal zero. Every FEEL site runs them."""
    errors: list[str] = []
    _arithmetic(node, field_types or {}, errors)
    _calls(node, errors)
    return errors


def _quantified(node: dict, allowed: set[str], errors: list[str]) -> None:
    """A quantifier's variable is in scope for its predicate only."""
    if node.get("t") == "quant":
        errors.extend(
            f'unknown field "{name}"'
            for name in identifiers(node["predicate"])
            if name not in allowed | {node["variable"]}
        )
    for key in ("l", "r", "e", "c", "a", "b", "target", "collection"):
        if isinstance(node.get(key), dict):
            _quantified(node[key], allowed, errors)
    for item in node.get("list", []) + node.get("args", []):
        _quantified(item, allowed, errors)


def validate(node: dict, allowed_fields: set[str], field_types: dict[str, str] | None = None) -> list[str]:
    errors = [f'unknown field "{name}"' for name in identifiers(node) if name not in allowed_fields]
    _quantified(node, allowed_fields, errors)
    _arithmetic(node, field_types or {}, errors)
    _calls(node, errors)
    return errors


_ARITHMETIC = {"+", "-", "*", "/"}


def _arithmetic(node: dict, types: dict[str, str], errors: list[str]) -> None:
    """The arithmetic gates of 0002's 2026-08-14 amendment: an operand declared string or boolean
    is not arithmetic, and a literal zero divisor never is. An absent type skips the type check."""
    t = node.get("t")
    if t == "bin":
        if node["op"] in _ARITHMETIC:
            _operand(node["l"], types, errors)
            _operand(node["r"], types, errors)
            if node["op"] == "/" and node["r"].get("t") == "num" and node["r"]["v"] == 0:
                errors.append("division by a literal zero")
        _arithmetic(node["l"], types, errors)
        _arithmetic(node["r"], types, errors)
    elif t in {"or", "and"}:
        _arithmetic(node["l"], types, errors)
        _arithmetic(node["r"], types, errors)
    else:
        for child in _children(node):
            _arithmetic(child, types, errors)


def _operand(node: dict, types: dict[str, str], errors: list[str]) -> None:
    name = None
    if node.get("t") == "id":
        name = node["name"]
    elif node.get("t") == "path" and node["target"].get("t") == "id":
        name = f'{node["target"]["name"]}.{node["property"]}'
    declared = types.get(name) if name else None
    if declared in {"string", "boolean"}:
        errors.append(f'arithmetic on the {declared} field "{name}"')
    if node.get("t") in {"str", "bool"}:
        errors.append("arithmetic on a " + ("string" if node["t"] == "str" else "boolean") + " literal")


def duration_days(node: dict) -> int:
    """A duration is always a literal, so its day count is computed here rather than by emitted
    code. Weeks are days; months and years are not, since their length depends on the date."""
    if node.get("t") != "str":
        raise FeelError("duration() takes a string literal")
    match = re.match(r"^P(\d+)([DW])$", node["v"])
    if match is None:
        raise FeelError(f'unsupported duration "{node["v"]}" - use P<n>D or P<n>W')
    return int(match.group(1)) * (7 if match.group(2) == "W" else 1)


def compile_to_python(node: dict, id_to_py: Callable[[str], str]) -> tuple[str, bool, bool]:
    """Compile a FEEL AST to a Python expression; `id_to_py` maps a free name to its source."""
    uses = {"today": False, "now": False}
    depth = [0]

    def emit(n: dict, scope: dict, negated: bool = False) -> str:
        t = n["t"]
        if t == "or":
            return f"({emit(n['l'], scope)} or {emit(n['r'], scope)})"
        if t == "and":
            return f"({emit(n['l'], scope)} and {emit(n['r'], scope)})"
        if t == "not":
            inner = n["e"]
            if inner["t"] == "bin" and inner["op"] in _NEGATED:
                return emit({**inner, "op": _NEGATED[inner["op"]]}, scope)
            if inner["t"] == "in":
                items = ", ".join(emit(item, scope) for item in inner["list"])
                return f"({emit(inner['e'], scope)} not in [{items}])"
            if inner["t"] == "call" and inner["fn"] in ("contains", "list contains"):
                return emit(inner, scope, negated=True)
            return f"(not ({emit(inner, scope)}))"
        if t == "bin":
            # `validUntil + duration("P14D")` is a date shift, not a sum.
            if n["op"] in ("+", "-") and n["r"].get("fn") == "duration":
                sign = "" if n["op"] == "+" else "-"
                days = f"{sign}{duration_days(n['r']['args'][0])}"
                return (
                    f"(__import__('datetime').date.fromisoformat({emit(n['l'], scope)})"
                    f" + __import__('datetime').timedelta(days={days})).isoformat()"
                )
            # FEEL yields null on a zero divisor and null in a predicate is false; nan carries
            # that, since every comparison against nan is False - and it avoids ZeroDivisionError.
            if n["op"] == "/":
                return f"(float('nan') if ({emit(n['r'], scope)}) == 0 else {emit(n['l'], scope)} / {emit(n['r'], scope)})"
            op = "==" if n["op"] == "=" else n["op"]
            if op in _IDENTITY and (n["l"]["t"] in _SINGLETONS or n["r"]["t"] in _SINGLETONS):
                # null equals only null and a number is never true: identity is the FEEL meaning
                op = _IDENTITY[op]
            return f"({emit(n['l'], scope)} {op} {emit(n['r'], scope)})"
        if t == "in":
            items = ", ".join(emit(item, scope) for item in n["list"])
            return f"({emit(n['e'], scope)} in [{items}])"
        if t == "path":
            # an object-typed field arrives as a dict, so a property is a lookup
            return f"({emit(n['target'], scope)} or {{}}).get({n['property']!r})"
        if t == "quant":
            collection = emit(n["collection"], scope)
            predicate = emit(n["predicate"], {**scope, n["variable"]: n["variable"]})
            builtin = "all" if n["every"] else "any"
            return f"{builtin}({predicate} for {n['variable']} in ({collection} or []))"
        if t == "filter":
            depth[0] += 1
            item = f"_item{depth[0]}"
            # FEEL puts the item's own entries in scope inside the brackets, shadowing outer names
            inner = {**scope, "item": item, "__item__": item}
            condition = emit(n["cond"], inner)
            depth[0] -= 1
            return f"[{item} for {item} in ({emit(n['target'], scope)} or []) if {condition}]"
        if t == "ctx":
            entries = ", ".join(f"{key!r}: {emit(value, scope)}" for key, value in n["entries"])
            return "{" + entries + "}"
        if t == "id":
            name = n["name"]
            if name in scope:
                return scope[name]
            item = scope.get("__item__")
            outer = id_to_py(name)
            if item is not None:
                return f"({item}.get({name!r}) if isinstance({item}, dict) and {name!r} in {item} else {outer})"
            return outer
        if t == "str":
            return repr(n["v"])
        if t == "num":
            return repr(n["v"])
        if t == "bool":
            return "True" if n["v"] else "False"
        if t == "null":
            return "None"
        if t == "neg":
            return f"-({emit(n['e'], scope)})"
        if t == "cond":
            return f"(({emit(n['a'], scope)}) if ({emit(n['c'], scope)}) else ({emit(n['b'], scope)}))"
        if t == "call":
            if n["fn"] in ("today", "now"):
                uses[n["fn"]] = True
                return n["fn"]
            args = [emit(a, scope) for a in n["args"]]
            if n["fn"] == "date":
                # an ISO-8601 date is already this family's wire form, so date() only normalises it
                return f"__import__('datetime').date.fromisoformat({args[0]}).isoformat()"
            if n["fn"] == "duration":
                return str(duration_days(n["args"][0]))
            if n["fn"] == "count":
                return f"len({args[0]} or [])"
            if n["fn"] == "sum":
                return f"sum({args[0]} or [])"
            if n["fn"] == "starts with":
                return f"str({args[0]}).startswith(str({args[1]}))"
            if n["fn"] == "ends with":
                return f"str({args[0]}).endswith(str({args[1]}))"
            member = "not in" if negated else "in"
            if n["fn"] == "list contains":
                return f"({args[1]} {member} ({args[0]} or []))"
            return f"(str({args[1]}) {member} str({args[0]}))"
        raise FeelError(f"cannot compile node {n!r}")

    expr = emit(node, {})
    return expr, uses["today"], uses["now"]
