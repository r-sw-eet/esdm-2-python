"""The FEEL subset of esdm-extensions proposal 0002.

Lex, recursive-descent parse, check names and types against the schemas of the model, compile to
Python over the emitted runtime (`shared/feel.py`). Precedence: or < and < comparison < primary.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .model import Field
from .runtime import feel as runtime
from .runtime.values import same

_TOKEN = re.compile(
    r"""(?P<ws>\s+)
      | (?P<num>[0-9]+(?:\.[0-9]+)?)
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
RUNTIME_SOURCE = Path(runtime.__file__).read_text()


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
        kind = match.lastgroup or ""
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
    def __init__(self, tokens: list[tuple[str, str]], contexts: bool) -> None:
        self.tokens = tokens
        self.contexts = contexts
        self.i = 0

    def _peek(self) -> tuple[str, str]:
        return self.tokens[self.i]

    def _next(self) -> tuple[str, str]:
        token = self.tokens[self.i]
        if token[0] != "eof":
            self.i += 1
        return token

    def _expect(self, value: str) -> None:
        kind, got = self._next()
        if got != value:
            raise FeelError(f"expected {value!r}, got {got!r}")

    def _name(self) -> str:
        kind, value = self._next()
        if kind not in ("name", "kw"):
            raise FeelError(f"expected a name, got {value!r}")
        return value

    def parse(self) -> dict:
        node = self._or()
        if self._peek()[0] != "eof":
            raise FeelError(f"trailing tokens: {self._peek()[1]!r}")
        return node

    def _or(self) -> dict:
        # `every x in xs satisfies p` and its `some` twin bind the variable for the predicate only.
        if self._peek() in (("kw", "every"), ("kw", "some")):
            every = self._next()[1] == "every"
            variable = self._name()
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
            node = {"t": "path", "target": node, "property": self._name()}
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
        if self._peek() == ("punc", "]"):
            self._next()
            return {"t": "in", "e": node, "list": []}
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
        if (kind, value) == ("punc", "{") and self.contexts:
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


def parse(source: str, contexts: bool = False) -> dict:
    """The expression; a context literal is no value of it, only the shape of a reaction rule (0006) and a payload (0010)."""
    return _Parser(tokenize(source), contexts).parse()


_ARITY = {"today": 0, "now": 0, "date": 1, "duration": 1, "starts with": 2, "ends with": 2,
          "contains": 2, "count": 1, "sum": 1, "list contains": 2}


@dataclass(frozen=True)
class Type:
    """What an expression gives, as far as the schemas of the model tell. `kind` is any, null, boolean,
    number, string, list, object or duration."""

    kind: str
    whole: bool | None = None  # False is a quotient or a fraction, None is not known
    time: str | None = None  # date or date-time, by `format` or as the result of a date function
    values: tuple | None = None
    literal: bool = False
    item: Type | None = None
    of: dict[str, Type] | None = None  # None: an object that declares no properties

    def __str__(self) -> str:
        return ("an " if self.kind == "object" else "a ") + self.kind


Scope = dict[str, Type]
ANY, NULL, BOOLEAN = Type("any"), Type("null"), Type("boolean")
WHOLE, DURATION = Type("number", whole=True), Type("duration")


def schema_type(raw) -> Type:
    """The type a JSON Schema declares; what it leaves open is `any`."""
    schema = raw if isinstance(raw, dict) else {}
    stated = schema.get("type")
    kinds = [kind for kind in (stated if isinstance(stated, list) else [stated]) if kind != "null"]
    values = None
    if isinstance(schema.get("enum"), list):
        values = tuple(schema["enum"])
    elif "const" in schema:
        values = (schema["const"],)
    kind = kinds[0] if len(kinds) == 1 else None
    if kind == "string":
        time = schema.get("format") if schema.get("format") in ("date", "date-time") else None
        return Type("string", time=time, values=values)
    if kind in ("integer", "number"):
        return Type("number", whole=True if kind == "integer" else None, values=values)
    if kind == "boolean":
        return BOOLEAN
    if kind == "array":
        return Type("list", item=schema_type(schema.get("items")))
    if kind == "object":
        properties = schema.get("properties")
        return Type("object", of=None if properties is None else {
            str(name): schema_type(inner) for name, inner in (properties if isinstance(properties, dict) else {}).items()})
    return ANY


def scope_of(fields: Iterable[Field]) -> Scope:
    return {field.name: schema_type(field.schema) for field in fields}


def _is_open(type_: Type) -> bool:
    return type_.kind in ("any", "null")


def _merged(a: Type, b: Type) -> Type:
    if a.kind == "null":
        return b
    if b.kind == "null":
        return a
    if a.kind != b.kind:
        return ANY
    values = a.values + b.values if a.values is not None and b.values is not None else None
    if a.kind == "number":
        whole = False if a.whole is False or b.whole is False else True if a.whole and b.whole else None
        return Type("number", whole=whole, values=values)
    if a.kind == "string":
        time = a.time if a.time == b.time else "date-time" if a.time and b.time else None
        return Type("string", time=time, values=values)
    if a.kind == "list":
        return Type("list", item=_merged(a.item or ANY, b.item or ANY))
    if a.kind == "object":
        return Type("object", of=None if a.of is None or b.of is None else common_scope([a.of, b.of]))
    return a


def mismatch(given: Type, to: Type) -> str | None:
    """Why a value of one type can never be one of the other, at any depth; None when it can."""
    if _is_open(given) or _is_open(to):
        return None
    if given.kind != to.kind:
        return f"is {given}, not {to}"
    if given.kind == "list":
        inner = mismatch(given.item or ANY, to.item or ANY)
        return None if inner is None else f"has items of which each {inner}"
    if given.kind == "object":
        for name, wanted in (to.of or {}).items():
            inner = mismatch(given.of[name], wanted) if given.of is not None and name in given.of else None
            if inner is not None:
                return f'has a "{name}" that {inner}'
    return None


def reads_clock(node: dict) -> bool:
    """Whether the expression reads the clock: what it says changes without any event."""
    return node["t"] == "call" and node["fn"] in ("today", "now") or any(reads_clock(child) for child in _children(node))


def common_scope(scopes: list[Scope]) -> Scope:
    """The common type of one name in several scopes; a name that one of them lacks is left out."""
    names = [name for name in scopes[0] if all(name in scope for scope in scopes)] if scopes else []
    return {name: functools.reduce(_merged, (scope[name] for scope in scopes)) for name in names}


def union_scope(scopes: Iterable[Scope]) -> Scope:
    """Every name of several scopes, with the common type where two of them have it."""
    out: Scope = {}
    for scope in scopes:
        for name, type_ in scope.items():
            out[name] = _merged(out[name], type_) if name in out else type_
    return out


def _children(node: dict) -> Iterator[dict]:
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


_ARITHMETIC = ("+", "-", "*", "/")
_ORDER = ("<", "<=", ">", ">=")


def _told(node: dict) -> str:
    """The text of a name or a path, else what the expression is."""
    kind = node["t"]
    if kind == "id":
        return f'"{node["name"]}"'
    if kind == "path":
        target = _told(node["target"])
        return f'{target[:-1]}.{node["property"]}"' if target.endswith('"') else f'"{node["property"]}"'
    if kind == "str":
        return f'the text "{node["v"]}"'
    if kind in ("num", "bool"):
        return str(node["v"]).lower()
    return f'{node["fn"]}()' if kind == "call" else "the expression"


def _is_name(node: dict) -> bool:
    return node["t"] in ("id", "path")


def _is_literal_date(type_: Type) -> bool:
    return type_.kind == "string" and type_.literal and runtime.date((type_.values or ("",))[0]) is not None


def _is_time(*types: Type) -> bool:
    return any(type_.kind == "string" and type_.time is not None for type_ in types)


class _Check:
    def __init__(self) -> None:
        self.errors: list[str] = []

    def fail(self, message: str) -> Type:
        self.errors.append(message)
        return ANY

    def type(self, node: dict, scope: Scope) -> Type:
        return getattr(self, "_" + node["t"])(node, scope)

    def _str(self, node: dict, scope: Scope) -> Type:
        return Type("string", values=(node["v"],), literal=True)

    def _num(self, node: dict, scope: Scope) -> Type:
        return Type("number", whole=float(node["v"]).is_integer(), values=(node["v"],), literal=True)

    def _bool(self, node: dict, scope: Scope) -> Type:
        return BOOLEAN

    def _null(self, node: dict, scope: Scope) -> Type:
        return NULL

    def _id(self, node: dict, scope: Scope) -> Type:
        name = node["name"]
        if name in scope:
            return scope[name]
        return scope["*"] if "*" in scope else self.fail(f'unknown field "{name}"')

    def _ctx(self, node: dict, scope: Scope) -> Type:
        return self.fail("a context literal is no value")

    def _or(self, node: dict, scope: Scope) -> Type:
        self.boolean(node["l"], scope, f'a side of "{node["t"]}"')
        self.boolean(node["r"], scope, f'a side of "{node["t"]}"')
        return BOOLEAN

    _and = _or

    def _not(self, node: dict, scope: Scope) -> Type:
        self.boolean(node["e"], scope, "the argument of not()")
        return BOOLEAN

    def _neg(self, node: dict, scope: Scope) -> Type:
        return self.number(node["e"], scope) or ANY

    def _cond(self, node: dict, scope: Scope) -> Type:
        self.boolean(node["c"], scope, 'the condition of "if"')
        return _merged(self.type(node["a"], scope), self.type(node["b"], scope))

    def _quant(self, node: dict, scope: Scope) -> Type:
        item = self.list(node["collection"], scope, '"every"' if node["every"] else '"some"')
        self.boolean(node["predicate"], {**scope, node["variable"]: item}, 'the condition after "satisfies"')
        return BOOLEAN

    def _filter(self, node: dict, scope: Scope) -> Type:
        item = self.list(node["target"], scope, "a filter")
        properties = item.of or {} if item.kind == "object" else {}
        node["names"] = tuple(properties)
        self.boolean(node["cond"], {**scope, **properties, "item": item}, "the condition of a filter")
        return Type("list", item=item)

    def _in(self, node: dict, scope: Scope) -> Type:
        value = self.type(node["e"], scope)
        items = [self.type(item, scope) for item in node["list"]]
        for item, type_ in zip(node["list"], items):
            self.equal(node["e"], value, item, type_)
        node["time"] = node.get("time", False) or _is_time(value, *items)
        return BOOLEAN

    def boolean(self, node: dict, scope: Scope, what: str) -> None:
        type_ = self.type(node, scope)
        if not _is_open(type_) and type_.kind != "boolean":
            self.fail(f"{what} is {type_}, not a boolean")

    def _path(self, node: dict, scope: Scope) -> Type:
        target, name = self.type(node["target"], scope), node["property"]
        if _is_open(target):
            return ANY
        if target.kind != "object":
            return self.fail(f'unknown field "{name}": {_told(node["target"])} is {target}, not an object')
        if target.of is None:
            return ANY
        return target.of[name] if name in target.of else self.fail(f'unknown field "{name}" in {_told(node)}')

    def list(self, node: dict, scope: Scope, what: str) -> Type:
        """The item type of a list; what is no list is an error."""
        type_ = self.type(node, scope)
        if type_.kind == "list":
            return type_.item or ANY
        return ANY if _is_open(type_) else self.fail(f"{what} needs a list, {_told(node)} is {type_}")

    def number(self, node: dict, scope: Scope) -> Type | None:
        """An operand of arithmetic; None after an error."""
        before = len(self.errors)
        type_ = self.type(node, scope)
        if type_.kind == "number":
            return type_
        if _is_open(type_):
            return Type("number") if len(self.errors) == before else None
        if _is_name(node):
            self.fail(f"arithmetic on the {type_.kind} field {_told(node)}")
        else:
            self.fail(f"arithmetic on a {type_.kind} {'literal' if node['t'] in ('str', 'bool') else 'value'}")
        return None

    def _bin(self, node: dict, scope: Scope) -> Type:
        op, left, right = node["op"], node["l"], node["r"]
        if op not in _ARITHMETIC:
            a, b = self.type(left, scope), self.type(right, scope)
            node["time"] = node.get("time", False) or _is_time(a, b)
            if not self.equal(left, a, right, b, op):
                return ANY
            if op in _ORDER and {a.kind, b.kind} & {"boolean", "list", "object"}:
                self.fail(f'"{op}" has no order between a {a.kind} and a {b.kind}')
            return BOOLEAN
        if right["t"] == "call" and right["fn"] == "duration":
            return self.shifted(node, scope)
        x, y = self.number(left, scope), self.number(right, scope)
        if op == "/" and right["t"] == "num" and right["v"] == 0:
            return self.fail("division by a literal zero")
        if x is None or y is None:
            return ANY
        fraction = op == "/" or x.whole is False or y.whole is False
        return Type("number", whole=False if fraction else True if x.whole and y.whole else None)

    def shifted(self, node: dict, scope: Scope) -> Type:
        value = self.type(node["l"], scope)
        self.type(node["r"], scope)
        if node["op"] not in ("+", "-"):
            return self.fail("arithmetic on a duration: only a date plus or minus a duration is known")
        if not _is_open(value) and value.time is None and not _is_literal_date(value):
            return self.fail(f"arithmetic on a date: {_told(node['l'])} is {value} without the format date or date-time")
        return Type("string", time=value.time)

    def equal(self, left: dict, a: Type, right: dict, b: Type, op: str = "=") -> bool:
        """Whether two values can be equal at all: the same type, a declared value, a date with a date."""
        if _is_open(a) or _is_open(b):
            return True
        if "duration" in (a.kind, b.kind) or a.kind != b.kind:
            self.fail(f"{_told(left)} is {a} and {_told(right)} is {b}, they do not compare")
            return False
        if a.kind == "string":
            for one, type_, other, against in ((left, a, right, b), (right, b, left, a)):
                if type_.time and not _is_name(one) and not against.time and not _is_literal_date(against) \
                        and not _is_time_text(against):
                    self.fail(f"{_told(other)} is compared with a date, but has not the format date or date-time")
                    return False
        if op in _ORDER:
            return True
        for known, value, node in ((a, b, right), (b, a, left)):
            if known.values is not None and not known.literal and value.literal and not _holds(known.values, value.values):
                self.fail(f"{_told(node)} is none of the declared values ({_listed(known.values)})")
                return False
        return True

    def _call(self, node: dict, scope: Scope) -> Type:
        fn, args, arity = node["fn"], node["args"], _ARITY[node["fn"]]
        types = [] if fn in ("count", "sum") else [self.type(argument, scope) for argument in args]
        if arity != len(args):
            return self.fail(f"{fn} takes {arity} argument{'' if arity == 1 else 's'}, got {len(args)}")
        if fn in ("today", "now"):
            return Type("string", time="date" if fn == "today" else "date-time")
        if fn == "duration":
            try:
                duration_days(args[0])
            except FeelError as error:
                self.fail(str(error))
            return DURATION
        if fn == "count":
            self.list(args[0], scope, "count()")
            return WHOLE
        if fn == "sum":
            item = self.list(args[0], scope, "sum()")
            if not _is_open(item) and item.kind != "number":
                self.fail(f"sum() needs a list of numbers, {_told(args[0])} is a list of {item.kind} items")
            return Type("number", whole=item.whole)
        if fn == "list contains":
            if types[0].kind == "list":
                inner = types[0].item or ANY
                self.equal(args[0], inner, args[1], types[1])
                node["time"] = node.get("time", False) or _is_time(inner, types[1])
            elif not _is_open(types[0]):
                self.fail(f"list contains() needs a list, {_told(args[0])} is {types[0]}")
            return BOOLEAN
        for argument, type_ in zip(args, types):
            if not _is_open(type_) and type_.kind != "string":
                self.fail(f"{fn}() needs a text, {_told(argument)} is {type_}")
        if fn != "date":
            return BOOLEAN
        if args[0]["t"] == "str" and runtime.date(args[0]["v"]) is None:
            self.fail(f'date("{args[0]["v"]}") is no existing day')
        return Type("string", time="date")

    def wanted(self, type_: Type, wanted: Type, node: dict) -> None:
        if _is_open(type_) or _is_open(wanted):
            return
        if type_.kind != wanted.kind:
            self.fail(f"{_told(node)} is {type_}, the field is {wanted}")
            return
        inner = mismatch(type_, wanted)
        if inner is not None:
            self.fail(f"{_told(node)} {inner}, as the field is")
        if type_.kind == "number" and wanted.whole is True and type_.whole is False:
            self.fail("a division or a fraction cannot fill an integer field")
        if wanted.values is not None and type_.values is not None:
            for value in type_.values:
                if not _holds(wanted.values, (value,)):
                    self.fail(f'"{value}" is none of the declared values ({_listed(wanted.values)})')
                    return


def _is_time_text(type_: Type) -> bool:
    return type_.literal and re.match(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T", str((type_.values or ("",))[0])) is not None


def _holds(known: tuple, values: tuple | None) -> bool:
    return values is not None and any(same(one, values[0]) for one in known)


def _listed(values: tuple) -> str:
    return ", ".join(str(value) for value in values)


def check(node: dict, scope: Scope, wanted: Type | str = "value") -> list[str]:
    """The model-aware gate of 0002: every name exists, the types fit, and the result is what the place
    asks for ("value", "predicate" or the type of a field). It also tells each filter the properties of
    its items and each comparison whether it is one of dates, so an expression is checked before it is compiled."""
    judged = _Check()
    type_ = judged.type(node, scope)
    if judged.errors:
        return judged.errors
    if wanted == "predicate":
        if type_.kind not in ("boolean", "any"):
            return [f"the rule gives {'null' if type_.kind == 'null' else type_}, not a boolean"]
    elif isinstance(wanted, Type):
        judged.wanted(type_, wanted, node)
    elif type_.kind == "duration":
        return ["a duration alone is no value"]
    return judged.errors


def read(source: str, scope: Scope, wanted: Type | str = "value") -> tuple[dict | None, list[str]]:
    """Parse and check in one step: the errors are those of both."""
    try:
        node = parse(source)
    except FeelError as error:
        return None, [str(error)]
    return node, check(node, scope, wanted)


def duration_days(node: dict) -> int:
    """Whole days of a duration literal; months and years have no fixed length, so FEEL knows none here."""
    match = re.fullmatch(r"P([0-9]+)([DW])", node["v"]) if node.get("t") == "str" else None
    if match is None:
        raise FeelError("duration() takes a literal of the form P<n>D or P<n>W")
    return int(match.group(1)) * (7 if match.group(2) == "W" else 1)


_OPERATORS = {"=": "eq", "!=": "ne", "<": "lt", "<=": "le", ">": "gt", ">=": "ge",
              "+": "add", "-": "sub", "*": "mul", "/": "div"}
_CALLS = {"today": "today", "now": "now", "date": "date", "count": "count", "sum": "sum_",
          "starts with": "starts_with", "ends with": "ends_with", "contains": "contains",
          "list contains": "list_contains"}


def compile_to_python(node: dict, scope: Callable[[str], str], depth: int = 0) -> str:
    """A FEEL expression as Python over the emitted runtime (`shared/feel.py`, imported as `feel`);
    `scope` maps a free name to its source."""
    def emit(n: dict) -> str:
        return compile_to_python(n, scope, depth)

    def inside(names: dict[str, str]) -> Callable[[str], str]:
        return lambda name: names[name] if name in names else scope(name)

    t = node["t"]
    if t in ("or", "and"):
        return f"feel.{t}_({emit(node['l'])}, {emit(node['r'])})"
    if t == "not":
        return f"feel.not_({emit(node['e'])})"
    if t == "neg":
        return f"feel.neg({emit(node['e'])})"
    if t == "bin":
        # `validUntil + duration("P14D")` is a date shift, not a sum.
        if node["op"] in ("+", "-") and node["r"].get("fn") == "duration":
            return f"feel.shift({emit(node['l'])}, {'-' if node['op'] == '-' else ''}{emit(node['r'])})"
        return f"feel.{_OPERATORS[node['op']]}{'_time' if node.get('time') else ''}({emit(node['l'])}, {emit(node['r'])})"
    if t == "in":
        items = ", ".join(emit(item) for item in node["list"])
        return f"feel.within({emit(node['e'])}, [{items}]{', feel.eq_time' if node.get('time') else ''})"
    if t == "path":
        return f"feel.path({emit(node['target'])}, {node['property']!r})"
    if t == "quant":
        # The underscore keeps a variable apart from the names and keywords of Python.
        variable = "_" + node["variable"]
        predicate = compile_to_python(node["predicate"], inside({node["variable"]: variable}), depth)
        return f"feel.{'every' if node['every'] else 'some'}({emit(node['collection'])}, lambda {variable}: {predicate})"
    if t == "filter":
        item = f"item{depth}"
        names = {**{name: f"feel.path({item}, {name!r})" for name in node["names"]}, "item": item}
        return f"feel.filter_({emit(node['target'])}, lambda {item}: {compile_to_python(node['cond'], inside(names), depth + 1)})"
    if t == "ctx":
        return "{" + ", ".join(f"{key!r}: {emit(value)}" for key, value in node["entries"]) + "}"
    if t == "id":
        return scope(node["name"])
    if t in ("str", "num", "bool"):
        return repr(node["v"])
    if t == "null":
        return "None"
    if t == "cond":
        return f"({emit(node['a'])} if {compile_predicate(node['c'], scope, depth)} else {emit(node['b'])})"
    if t == "call":
        if node["fn"] == "duration":
            return str(duration_days(node["args"][0]))
        arguments = [emit(argument) for argument in node["args"]] + (["feel.eq_time"] if node.get("time") else [])
        return f"feel.{_CALLS[node['fn']]}({', '.join(arguments)})"
    raise FeelError(f"cannot compile node {node!r}")


def compile_predicate(node: dict, scope: Callable[[str], str], depth: int = 0) -> str:
    """A guard, an invariant or a condition: null counts as false."""
    return f"feel.holds({compile_to_python(node, scope, depth)})"


_NEVER_NULL = ("string", "boolean", "integer", "number", "array", "object")


def compile_mapping(entries: Iterable[tuple[str, dict]], fields: dict[str, Field], scope: Callable[[str], str]) -> str:
    """The data of a command as a dict: a null for an optional field that has a type leaves the field out."""
    out = []
    for name, node in entries:
        field, value = fields.get(name), compile_to_python(node, scope)
        optional = field is not None and not field.required and field.json_type in _NEVER_NULL
        out.append(f"**feel.given({name!r}, {value})" if optional else f"{name!r}: {value}")
    return "{" + ", ".join(out) + "}"
