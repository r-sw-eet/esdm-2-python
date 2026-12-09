"""Proposals 0008 (query parameters) and 0009 (search index), generator side.

Validates a FEEL query against its read model and renders the per-query spec that the emitted
`shared/query.py` runtime (a verbatim copy of `runtime/query.py`) answers requests with.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from pathlib import Path

from .feel import FeelError, Scope, Type, check, compile_predicate, parse, read, scope_of
from .model import NAMESPACE, Field, Findings, NamedRule, Query, ReadModel, known
from .runtime import values

RESERVED = ("page", "pageSize", "sort")
SEARCH_RESERVED = ("q", "near")
_ROW = {"t": "id", "name": "row"}
_RUNTIME = Path(__file__).resolve().parent / "runtime"
RUNTIME_SOURCE = (_RUNTIME / "query.py").read_text()
ROWS_SOURCE = (_RUNTIME / "rows.py").read_text()
MONGO_SOURCE = (_RUNTIME / "mongo.py").read_text()

_FIELDS = "esdm-extensions.io/search-fields"
_GEO = "esdm-extensions.io/geo-point"
_FACETS = "esdm-extensions.io/facets"
_SETTINGS = (
    "esdm-extensions.io/search-prefix",
    "esdm-extensions.io/search-typos",
    "esdm-extensions.io/search-second-spelling",
    "esdm-extensions.io/search-synonyms",
    "esdm-extensions.io/search-stemming",
    "esdm-extensions.io/search-prefixes",
)


def _split(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def rules(query: Query) -> list[NamedRule]:
    """The constraints that are applied; one in prose has a warning."""
    return [c for c in query.constraints if c.feel]


def search_fields(rm: ReadModel) -> list[tuple[str, float]] | None:
    raw = rm.annotations.get(_FIELDS)
    if raw is None or rm.paradigm != "search-index":
        return None
    parts = [part.partition("^") for part in _split(raw)]
    return [(name.strip(), float(weight) if mark else 1.0) for name, mark, weight in parts]


def geo_point(rm: ReadModel) -> tuple[str, str] | None:
    raw = rm.annotations.get(_GEO)
    if raw is None or rm.paradigm != "search-index":
        return None
    parts = _split(raw)
    return (parts[0], parts[1]) if len(parts) == 2 else None


def facets(query: Query) -> list[str]:
    return _split(query.annotations.get(_FACETS, ""))


def search_settings(rm: ReadModel) -> dict:
    """The read model's matching settings (0009 §1), defaults filled in."""
    a = rm.annotations
    prefix = a.get("esdm-extensions.io/search-prefix", "3").strip()
    typos = a.get("esdm-extensions.io/search-typos", "5, 9").strip()
    second = a.get("esdm-extensions.io/search-second-spelling", "on").strip()
    stemming = a.get("esdm-extensions.io/search-stemming", "off").strip()
    prefixes = a.get("esdm-extensions.io/search-prefixes", "").strip()
    synonyms: dict[str, list[str]] = {}
    for line in a.get("esdm-extensions.io/search-synonyms", "").splitlines():
        if "=" not in line:
            continue
        word, partners = line.split("=", 1)
        synonyms[word.strip()] = _split(partners)
    branches = None
    if prefixes:
        named = prefixes.split(":", 1)[1] if ":" in prefixes else "branchTitles"
        branches = _split(named)
    return {
        "prefix": None if prefix == "off" else int(prefix),
        "typos": None if typos == "off" else tuple(int(n) for n in _split(typos)),
        "second": second != "off",
        "synonyms": synonyms,
        "stemming": stemming == "light",
        "branches": branches,
    }


def _is_text(column: Field | None) -> bool:
    """A string or a list of strings."""
    return column is not None and (
        column.json_type == "string"
        or column.json_type == "array" and column.element is not None and column.element.json_type == "string")


def _settings(rm: ReadModel) -> list[str]:
    """The search settings whose value is outside its form (0009 section 1)."""
    def typos(value: str) -> bool:
        found = re.fullmatch(r"([0-9]+)\s*,\s*([0-9]+)", value)
        return value == "off" or found is not None and 1 <= int(found[1]) <= int(found[2])

    forms: dict[str, tuple[Callable[[str], bool], str]] = {
        "search-prefix": (lambda value: value == "off" or bool(re.fullmatch(r"[1-9][0-9]*", value)),
                          "is not a whole number or off"),
        "search-typos": (typos, 'is not "a, b" with 1 <= a <= b, or off'),
        "search-second-spelling": (lambda value: value in ("on", "off"), "is not on or off"),
        "search-stemming": (lambda value: value in ("off", "light"), "is not off or light"),
        "search-prefixes": (lambda value: not value or bool(re.fullmatch(r"branches(\s*:\s*.+)?", value)),
                            'is not "branches" or "branches: <fields>"'),
    }
    errors = []
    for name, (fits, form) in forms.items():
        value = rm.annotations.get(NAMESPACE + name)
        if value is not None and not fits(value.strip()):
            errors.append(f'{name} "{value}" {form}')
    prefixes = rm.annotations.get(NAMESPACE + "search-prefixes", "").strip()
    if prefixes and not errors and not any(rm.columns.has(name) for name in search_settings(rm)["branches"]):
        errors.append(f'search-prefixes names no field of "{rm.name}"')
    for line in filter(None, map(str.strip, rm.annotations.get(NAMESPACE + "search-synonyms", "").splitlines())):
        word, mark, partners = line.partition("=")
        # [^\W_] is a letter or a digit
        if not mark or not all(re.fullmatch(r"[^\W_]+", w.strip()) for w in [word, *partners.split(",")]):
            errors.append(f'search-synonyms entry "{line}" is not "a = b, c" of words')
    return errors


def read_model_findings(rm: ReadModel) -> Findings:
    """The gates of 0009 that need no query, so a read model nothing reads is judged as well."""
    found = Findings()

    def fail(code: str, message: str) -> None:
        found.errors.append(f'0009 {code}: read model "{rm.name}": {message}')

    raw, geo = rm.annotations.get(_FIELDS), rm.annotations.get(_GEO)
    if rm.paradigm != "search-index" and (raw is not None or geo is not None):
        fail("E1", "search-fields or geo-point without the paradigm search-index")
        return found
    if raw is None:
        for key in [key for key in _SETTINGS if key in rm.annotations]:
            fail("E9", f'"{key}" without search-fields')
        if rm.paradigm == "search-index":
            found.warnings.append(f'0009 W1: read model "{rm.name}": search-index without search-fields')
        return found
    for part in _split(raw):
        name, mark, weight = (piece.strip() for piece in part.partition("^"))
        if not _is_text(rm.columns.field(name)):
            fail("E2", f'search field "{name}" is not a string or string array of "{rm.name}"')
        elif mark and (not re.fullmatch(r"[0-9]+(\.[0-9]+)?", weight) or float(weight) <= 0 or float(weight) * 2 % 1):
            fail("E2", f'weight of "{name}" is not a positive multiple of 0.5')
    for message in _settings(rm):
        fail("E9", message)
    if geo is not None:
        parts = [part.strip() for part in geo.split(",")]
        for name in parts:
            column = rm.columns.field(name)
            if column is None or column.json_type != "number" or not column.required:
                fail("E7", f'geo-point field "{name}" is not a required number')
        if len(parts) != 2:
            fail("E7", f"geo-point names {len(parts)} fields, not two")
    return found


def _param_schema(raw: dict) -> dict:
    keep = ("type", "enum", "default", "minimum", "maximum", "maxLength", "format")
    out = {k: raw[k] for k in keep if k in raw}
    if raw.get("type") == "array":
        items = raw.get("items") or {}
        out["items"] = {k: items[k] for k in keep if k in items}
    return out


def parameters(query: Query) -> dict[str, dict]:
    props = query.raw_parameters.get("properties") or {}
    return {str(name): _param_schema(spec if isinstance(spec, dict) else {}) for name, spec in props.items()}


class _NoSelector(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _Selector:
    """The forms of 0008 section 2: which parameters a constraint reads, else why it is none."""

    def __init__(self, names: Iterable[str], rm: ReadModel) -> None:
        self.names, self.rm = set(names), rm
        self.used: set[str] = set()

    def _row(self, node: dict) -> bool:
        if node["t"] != "path" or node["target"]["t"] != "id" or node["target"]["name"] != "row":
            return False
        if not self.rm.columns.has(node["property"]):
            raise _NoSelector("0008 E2", f'"row.{node["property"]}" is not a field of the read model')
        return True

    def _parameter(self, node: dict) -> bool:
        if node["t"] != "id":
            return False
        if node["name"] not in self.names:
            raise _NoSelector("0008 E2", f'"{node["name"]}" is neither row nor a parameter')
        self.used.add(node["name"])
        return True

    def _compared(self, left: dict, right: dict) -> bool:
        """A field with a value, or a parameter with a literal."""
        literals = ("str", "num", "bool", "null")
        for one, other in ((left, right), (right, left)):
            if self._row(one):
                return self._parameter(other) or other["t"] in literals
        return any(self._parameter(one) and other["t"] in literals for one, other in ((left, right), (right, left)))

    def _fits(self, node: dict) -> bool:
        if node["t"] in ("and", "or"):
            self.read(node["l"])
            self.read(node["r"])
            return True
        if node["t"] == "not":
            self.read(node["e"])
            return True
        if node["t"] == "bin" and node["op"] in ("=", "!=", "<", "<=", ">", ">="):
            return self._compared(node["l"], node["r"])
        if node["t"] == "call" and node["fn"] == "list contains" and len(node["args"]) == 2:
            items, value = node["args"]
            return self._row(value) and self._parameter(items) or self._row(items) and self._parameter(value)
        if node["t"] == "quant" and not node["every"] and self._row(node["collection"]):
            test = node["predicate"]
            return test["t"] == "call" and test["fn"] == "list contains" and len(test["args"]) == 2 \
                and test["args"][1] == {"t": "id", "name": node["variable"]} and self._parameter(test["args"][0])
        return False

    def read(self, node: dict) -> None:
        if not self._fits(node):
            raise _NoSelector("0008 E1", "not a selector of 0008 section 2")


def _constraint_scope(query: Query, rm: ReadModel) -> Scope:
    return {**scope_of(query.parameters), "row": Type("object", of=scope_of(rm.columns))}


def constraint(query: Query, rm: ReadModel, rule: NamedRule) -> dict:
    """A constraint of a checked query, ready to compile."""
    return known(read(rule.rule, _constraint_scope(query, rm), "predicate")[0])


# The JSON Schema words a generated parser checks, by the type of the parameter; the others say something about it.
_ABOUT = ("type", "description", "title", "default", "examples", "$comment")
_CHECKED = {"string": ("enum", "maxLength", "format"), "integer": ("enum", "minimum", "maximum"),
            "number": ("enum", "minimum", "maximum"), "boolean": (), "array": ("items",)}


def _unchecked(name: str, schema: dict, nested: bool = False) -> list[str]:
    type_ = schema.get("type")
    words = _CHECKED.get(type_) if isinstance(type_, str) and not (nested and type_ == "array") else None
    if words is None:
        return [f'{name} has the type "{type_}", which no query string carries']
    errors = [f'{name} has "{word}", which no target checks' for word in schema if word not in _ABOUT and word not in words]
    if schema.get("format", "date") not in ("date", "date-time"):
        errors.append(f'{name} has the format "{schema["format"]}", which no target checks')
    return errors


def _parameter_errors(field: Field) -> list[str]:
    """0008 E7 and E8: no word of a parameter is left unchecked at run time, and a default fits its own schema."""
    errors = _unchecked(f'parameter "{field.name}"', field.schema)
    if field.element is not None:
        errors += _unchecked(f'an item of "{field.name}"', field.element.schema, nested=True)
    if errors:
        return [f"0008 E7: {error}" for error in errors]
    if not field.has_default:
        return []
    rule, issues = {k: v for k, v in field.schema.items() if k not in _ABOUT or k == "type"}, []  # type: ignore[var-annotated]
    values.judge(rule, field.default, (), issues)
    above = field.name == "pageSize" and isinstance(field.default, int) \
        and field.default > field.schema.get("maximum", field.default)  # has an error of its own
    return [f'0008 E8: the default {json.dumps(field.default, default=str)} of "{field.name}" breaks its own schema'] \
        if issues and not above else []


def query_findings(query: Query, rm: ReadModel) -> Findings:
    """The gates of 0008 and 0009 over one query and the read model it reads."""
    found, names = Findings(), [p.name for p in query.parameters]
    text_fields = search_fields(rm) if not read_model_findings(rm).errors else [("", 1.0)] if _FIELDS in rm.annotations else None

    def fail(code: str, message: str) -> None:
        found.errors.append(f'{code}: query "{query.name}": {message}')

    def warn(code: str, message: str) -> None:
        found.warnings.append(f'{code}: query "{query.name}": {message}')

    for prose in [c for c in query.constraints if not c.feel]:
        warn("0008 W1", f'constraint "{prose.name}" is prose, so it is not applied')
    items = (query.result.get("properties") or {}).get("items")
    if not query.result_is_list and isinstance(items, dict) and items.get("type") == "array":
        warn("0008 W3", 'a one-row result has an array property "items"')

    for field in query.parameters:
        for error in _parameter_errors(field):
            code, _, message = error.partition(": ")
            fail(code, message)
        if field.name in RESERVED:
            if not query.result_is_list:
                fail("0008 E6", f'a one-row query declares the reserved "{field.name}"')
            expected = "string" if field.name == "sort" else "integer"
            if field.json_type != expected:
                fail("0008 E6", f'"{field.name}" must be of type {expected}')
        if field.name == "pageSize":
            maximum = field.schema.get("maximum")
            if maximum is None:
                fail("0008 E4", "pageSize is declared without maximum")
            elif isinstance(field.default, (int, float)) and field.default > maximum:
                fail("0008 E4", "the default of pageSize is above its maximum")
        if field.name in SEARCH_RESERVED and not query.result_is_list:
            fail("0009 E8", f"a one-row query declares {field.name}")
        if field.name == "q":
            if not text_fields:
                fail("0009 E3", "q without search fields")
            if field.json_type != "string" or "maxLength" not in field.schema:
                fail("0009 E3", "q must be a string with a maxLength")
        if field.name == "near" and field.json_type != "string":
            fail("0009 E6", "near must be a string")

    used: set[str] = set()
    compiled = 0
    for rule in rules(query):
        selector = _Selector(names, rm)
        try:
            node = parse(rule.rule)
            selector.read(node)
        except _NoSelector as error:
            fail(error.code, f'constraint "{rule.name}": {error}')
            continue
        except FeelError as error:
            fail("0008 E1", f'constraint "{rule.name}": {error}')
            continue
        for message in check(node, _constraint_scope(query, rm), "predicate"):
            fail("0008 E2", f'constraint "{rule.name}": {message}')
        compiled += 1
        used |= selector.used
    if compiled:
        for name in [n for n in names if n not in (*RESERVED, *SEARCH_RESERVED) and n not in used]:
            fail("0008 E5", f'parameter "{name}" is named by no constraint')
    if key_lookup(query) is not None and len(names) > 1:
        warn("0008 W2", "only the first parameter looks up the key")

    sort = query.parameters.field("sort")
    if sort is not None and not isinstance(sort.schema.get("enum"), list):
        fail("0008 E6", '"sort" has no enum, so no order is defined')
    for value in (sort.schema.get("enum") if sort is not None else None) or []:
        for part in str(value).split(","):
            name = part.removeprefix("-")
            if name in ("relevance", "distance"):
                code = "0009 E5" if name == "relevance" else "0009 E6"
                if part.startswith("-"):
                    fail(code, f'"-{name}" is not allowed')
                if name == "relevance" and "q" not in names:
                    fail(code, "relevance without q")
                if name == "distance" and (geo_point(rm) is None or "near" not in names):
                    fail(code, "distance needs a geo-point and near")
                continue
            column = rm.columns.field(name)
            if column is None or not column.required:
                fail("0008 E3", f'sort "{value}" names "{name}", which is not a required field')
            elif column.json_type not in ("string", "number", "integer", "boolean"):
                fail("0008 E3", f'sort "{value}" names "{name}", whose type {column.json_type} has no order')

    stated = query.annotations.get(_FACETS)
    if text_fields:
        if stated is not None and not query.result_is_list:
            fail("0009 E8", "a one-row query carries facets")
        for name in facets(query):
            if not _is_text(rm.columns.field(name)):
                fail("0009 E4", f'facet "{name}" is not a string or string array')
        if "q" not in names:
            for name in [n for n in names if n in ("search", "query", "text")]:
                warn("0009 W2", f'"{name}" probably means q')
    elif stated is not None:
        fail("0009 E4", f'facets "{stated}" on "{rm.name}", which is no search index')
    if "near" in names and (geo_point(rm) is None or not text_fields):
        fail("0009 E6", "near without a geo-point on the read model")
    return found


def _read_by(node: dict) -> tuple[list[str], list[str]]:
    """The parameters and the fields of the row that a constraint reads."""
    params: set[str] = set()
    fields: set[str] = set()

    def walk(value, bound: frozenset[str]) -> None:
        if isinstance(value, (list, tuple)):
            for item in value:
                walk(item, bound)
        elif isinstance(value, dict) and value["t"] == "id" and value["name"] not in bound:
            params.add(value["name"])
        elif isinstance(value, dict) and value["t"] == "path" and value["target"] == _ROW:
            fields.add(value["property"])
        elif isinstance(value, dict):
            inner = bound | {value["variable"]} if value["t"] == "quant" else bound
            for part in ("l", "r", "e", "args", "collection", "predicate"):
                walk(value.get(part, ()), inner)

    walk(node, frozenset())
    return sorted(params), sorted(fields)


def _field_kind(rm: ReadModel, name: str) -> str:
    column = rm.columns.field(name)
    if column is None:
        return "text"
    if column.json_type == "string":
        return "bytes" if column.format in ("date", "date-time") else "text"
    if column.json_type in ("integer", "number", "boolean"):
        return "number"
    return "bytes"


def _literal(value) -> str:
    if isinstance(value, bool):
        return "True" if value else "False"
    if value is None:
        return "None"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, float) and value.is_integer():
        return repr(value)
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_literal(k)}: {_literal(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        inner = ", ".join(_literal(v) for v in value)
        return f"({inner},)" if isinstance(value, tuple) and len(value) == 1 else (
            f"({inner})" if isinstance(value, tuple) else f"[{inner}]"
        )
    return repr(value)


def key_lookup(query: Query) -> str | None:
    """A one-row query without constraints looks its key up by its first parameter (0008 W2)."""
    names = [str(n) for n in (query.raw_parameters.get("properties") or {})]
    if query.result_is_list or rules(query) or not names:
        return None
    return names[0]


def _is_row(node: dict, rm: ReadModel) -> str | None:
    if node.get("t") == "path" and node["target"] == _ROW:
        column = rm.columns.field(node["property"])
        if column is not None and column.json_type == "string":
            return node["property"]
    return None


def _is_row_strings(node: dict, rm: ReadModel) -> str | None:
    """`row.f` where f is an array of strings."""
    if node.get("t") == "path" and node["target"] == _ROW:
        column = rm.columns.field(node["property"])
        if column is not None and column.json_type == "array" and column.element is not None \
                and column.element.json_type == "string":
            return node["property"]
    return None


def store_filter(node: dict, rm: ReadModel, params: dict) -> list[str] | None:
    """A constraint a store can run with the same answer as the compiled test, as
    [op, field, param]: `row.f = p` (eq) and `list contains(ps, row.f)` (in) over a string
    column, `list contains(row.fs, p)` (has) and `some x in row.fs satisfies list contains(ps, x)`
    (any) over an array-of-strings column."""
    def param(n: dict, kind: str) -> str | None:
        if n.get("t") != "id" or n["name"] not in params:
            return None
        schema = params[n["name"]]
        if kind == "array":
            ok = schema.get("type") == "array" and (schema.get("items") or {}).get("type", "string") == "string"
        else:
            ok = schema.get("type", "string") == "string"
        return n["name"] if ok else None

    if node.get("t") == "bin" and node["op"] == "=":
        for row_side, param_side in ((node["l"], node["r"]), (node["r"], node["l"])):
            field, name = _is_row(row_side, rm), param(param_side, "string")
            if field and name:
                return ["eq", field, name]
    if node.get("t") == "call" and node["fn"] == "list contains" and len(node.get("args", [])) == 2:
        field, name = _is_row(node["args"][1], rm), param(node["args"][0], "array")
        if field and name:
            return ["in", field, name]
        field, name = _is_row_strings(node["args"][0], rm), param(node["args"][1], "string")
        if field and name:
            return ["has", field, name]
    if node.get("t") == "quant" and not node["every"]:
        predicate = node["predicate"]
        field = _is_row_strings(node["collection"], rm)
        if field and predicate.get("t") == "call" and predicate["fn"] == "list contains" \
                and len(predicate.get("args", [])) == 2 \
                and predicate["args"][1] == {"t": "id", "name": node["variable"]}:
            name = param(predicate["args"][0], "array")
            if name and name != node["variable"]:
                return ["any", field, name]
    return None


def index_fields(queries: list[Query], rm: ReadModel) -> list[str]:
    """The read-model fields an index must lead with: every field a query constraint compares,
    or on a searched read model (its rows narrow by words first) the fields compared with `=`."""
    own = [q for q in queries if q.read_model == rm.name]
    words_first = searched(own, rm) is not None
    out: list[str] = []
    for query in own:
        params = parameters(query)
        for rule in rules(query):
            node = constraint(query, rm, rule)
            if words_first:
                store = store_filter(node, rm, params)
                fields = [store[1]] if store and store[0] == "eq" else []
            else:
                fields = _read_by(node)[1]
            for name in fields:
                if name != rm.primary_key() and rm.columns.field(name) is not None and name not in out:
                    out.append(name)
    return out


def lookup_in_store(query: Query, rm: ReadModel) -> bool:
    """A key lookup the store can run: key and parameter are both strings or both integers."""
    name = key_lookup(query)
    column = rm.columns.field(rm.primary_key())
    if name is None or column is None:
        return False
    kind = parameters(query).get(name, {}).get("type", "string")
    return (kind, column.json_type) in (("string", "string"), ("integer", "integer"))


def compile_rule(node: dict) -> str:
    """A constraint over `row` and the parameters `p`."""
    return compile_predicate(node, lambda name: "row" if name == "row" else f"p[{name!r}]")


def spec_source(query: Query, rm: ReadModel, const: str) -> list[str]:
    """The `<CONST> = {...}` lines of one query's spec, with each constraint compiled to a lambda."""
    params = parameters(query)
    lines = [f"{const} = {{"]
    lines.append(f"    \"name\": {_literal(query.name)},")
    lines.append(f"    \"list\": {_literal(query.result_is_list)},")
    lines.append(f"    \"key\": {_literal(rm.primary_key())},")
    lines.append(f"    \"params\": {_literal(params)},")
    required = [str(r) for r in query.raw_parameters.get("required") or []]
    lines.append(f"    \"required\": {_literal(required)},")
    lookup = key_lookup(query)
    lines.append(f"    \"lookup\": {_literal(lookup)},")
    lines.append(f"    \"lookup_store\": {_literal(lookup_in_store(query, rm))},")
    lines.append("    \"constraints\": [")
    for rule in rules(query):
        node = constraint(query, rm, rule)
        names, fields = _read_by(node)
        expr = compile_rule(node)
        lines.append("        {")
        lines.append(f"            \"name\": {_literal(rule.name)},")
        lines.append(f"            \"params\": {_literal(names)},")
        lines.append(f"            \"fields\": {_literal(fields)},")
        lines.append(f"            \"test\": lambda row, p: {expr},")
        lines.append(f"            \"store\": {_literal(store_filter(node, rm, params))},")
        lines.append("        },")
    lines.append("    ],")
    lines.append(f"    \"fields\": {_literal(sort_kinds(query, rm))},")
    search = searched([query], rm)
    if search is not None:
        lines.append(f"    \"search\": {_literal(search)},")
    else:
        lines.append("    \"search\": None,")
    lines.append(f"    \"facets\": {_literal(facets(query))},")
    geo = geo_point(rm) if "near" in params else None
    lines.append(f"    \"geo\": {_literal(geo)},")
    lines.append("}")
    return lines


def sort_kinds(query: Query, rm: ReadModel) -> dict[str, str]:
    """Every field the query can sort by (its key last of all) and how the runtime compares it."""
    sort_fields = {rm.primary_key()}
    for value in (parameters(query).get("sort") or {}).get("enum", []):
        sort_fields |= {part.lstrip("-") for part in str(value).split(",")} - {"relevance", "distance"}
    return {name: _field_kind(rm, name) for name in sorted(sort_fields)}


def store_sorts(queries: list[Query], rm: ReadModel) -> dict[str, str]:
    """The fields a store can sort by in the runtime's order: text (it keeps a sort copy),
    a date or date-time string (byte order) and numbers. Arrays and objects stay in the runtime."""
    out: dict[str, str] = {}
    for query in queries:
        if query.read_model != rm.name or not query.result_is_list:
            continue
        for name, kind in sort_kinds(query, rm).items():
            column = rm.columns.field(name)
            if column is not None and (column.json_type == "string" or kind == "number"):
                out[name] = kind
    return dict(sorted(out.items()))


def searched(queries: list[Query], rm: ReadModel) -> dict | None:
    """The search config a store indexes words for: set when a query searches this read model."""
    fields = search_fields(rm)
    if fields is None or not any(q.read_model == rm.name and "q" in parameters(q) for q in queries):
        return None
    return {"fields": [list(f) for f in fields], **search_settings(rm)}


def catalog_params(query: Query) -> list[dict]:
    """0008 §5: each parameter with type, required, default, maximum and enum."""
    params = parameters(query)
    if query.result_is_list:
        params.setdefault("page", {"type": "integer", "minimum": 1, "default": 1})
        params.setdefault("pageSize", {"type": "integer", "minimum": 1, "maximum": 200, "default": 50})
    required = set(query.raw_parameters.get("required") or [])
    return [{"name": name, "type": schema.get("type", "string"), "required": name in required,
             "default": schema.get("default"), "maximum": schema.get("maximum"), "enum": schema.get("enum")}
            for name, schema in params.items()]


def catalog_search(query: Query, rm: ReadModel | None) -> dict | None:
    fields = search_fields(rm) if rm is not None else None
    if rm is None or fields is None or query.is_get():
        return None
    settings = search_settings(rm)
    return {
        "fields": [{"name": name, "weight": int(weight) if weight.is_integer() else weight} for name, weight in fields],
        "settings": {
            "search-prefix": settings["prefix"],
            "search-typos": settings["typos"],
            "search-second-spelling": settings["second"],
            "search-synonyms": list(settings["synonyms"].items()),
            "search-stemming": "light" if settings["stemming"] else "off",
            "search-prefixes": settings["branches"],
        },
        "facets": facets(query),
        "near": "near" in parameters(query) and geo_point(rm) is not None,
    }
