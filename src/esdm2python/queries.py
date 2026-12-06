"""Proposals 0008 (query parameters) and 0009 (search index), generator side.

Validates a FEEL query against its read model and renders the per-query spec that the emitted
`shared/query.py` runtime (a verbatim copy of `runtime/query.py`) answers requests with.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .feel import FeelError, compile_to_python, parse
from .model import Model, Query, ReadModel

RESERVED = ("page", "pageSize", "sort")
SEARCH_RESERVED = ("q", "near")
RUNTIME_SOURCE = (Path(__file__).resolve().parent / "runtime" / "query.py").read_text()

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
_WEIGHTED = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\^(\d+(?:\.\d+)?))?$")


def _split(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def search_fields(rm: ReadModel) -> list[tuple[str, float]] | None:
    raw = rm.annotations.get(_FIELDS)
    if raw is None or rm.paradigm != "search-index":
        return None
    out = []
    for part in _split(raw):
        match = _WEIGHTED.match(part)
        if match is None:
            raise FeelError(f'search field "{part}" is not <field>[^<weight>]')
        out.append((match.group(1), float(match.group(2) or 1)))
    return out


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


def _row_fields(node: dict) -> list[str]:
    found: list[str] = []

    def walk(n) -> None:
        if isinstance(n, dict):
            if n.get("t") == "path" and n["target"].get("t") == "id" and n["target"]["name"] == "row":
                found.append(n["property"])
                return
            for value in n.values():
                walk(value)
        elif isinstance(n, (list, tuple)):
            for value in n:
                walk(value)

    walk(node)
    return found


def _free_names(node: dict, bound: frozenset = frozenset()) -> list[str]:
    found: list[str] = []

    def walk(n, scope) -> None:
        if isinstance(n, dict):
            t = n.get("t")
            if t == "id":
                if n["name"] not in scope:
                    found.append(n["name"])
                return
            if t == "quant":
                walk(n["collection"], scope)
                walk(n["predicate"], scope | {n["variable"]})
                return
            if t == "path":
                walk(n["target"], scope)
                return
            for value in n.values():
                walk(value, scope)
        elif isinstance(n, (list, tuple)):
            for value in n:
                walk(value, scope)

    walk(node, bound)
    return found


_SELECTOR_NODES = {"bin", "and", "or", "not", "path", "id", "str", "num", "bool", "null", "quant", "call"}


def _is_selector(node: dict) -> bool:
    t = node.get("t")
    if t not in _SELECTOR_NODES:
        return False
    if t == "bin" and node["op"] not in ("=", "!=", "<", "<=", ">", ">="):
        return False
    if t == "call" and node["fn"] != "list contains":
        return False
    if t == "path" and node["target"].get("t") != "id":
        return False
    if t == "quant" and node["every"]:
        return False
    children = [v for k, v in node.items() if k in ("l", "r", "e", "collection", "predicate", "target")]
    children += node.get("args", [])
    return all(_is_selector(child) for child in children)


def validate(model: Model) -> list[str]:
    """0008 E1-E6 and the 0009 errors this generator relies on, for every FEEL query."""
    errors: list[str] = []
    for context in model.bounded_contexts:
        for query in context.queries:
            rm = context.read_model(query.read_model)
            if rm is None:
                continue
            errors.extend(f"{query.name}: {e}" for e in _validate_query(query, rm))
        for rm in context.read_models:
            errors.extend(f"{rm.name}: {e}" for e in _validate_read_model(rm))
    return errors


def _validate_read_model(rm: ReadModel) -> list[str]:
    errors: list[str] = []
    if rm.paradigm != "search-index" and (_FIELDS in rm.annotations or _GEO in rm.annotations):
        errors.append("search-fields or geo-point on a read model that is not paradigm: search-index (0009 E1)")
        return errors
    try:
        fields = search_fields(rm)
    except FeelError as error:
        return [f"{error} (0009 E2)"]
    for name, weight in fields or []:
        column = rm.columns.field(name)
        is_text = column is not None and (
            column.json_type == "string"
            or (column.json_type == "array" and column.element is not None and column.element.json_type == "string")
        )
        if not is_text:
            errors.append(f'search field "{name}" is not a string or list of strings of the read model (0009 E2)')
        if weight <= 0 or (weight * 2) != int(weight * 2):
            errors.append(f'search field "{name}" has a weight that is not a positive multiple of 0.5 (0009 E2)')
    geo = geo_point(rm)
    if _GEO in rm.annotations and rm.paradigm == "search-index":
        if geo is None:
            errors.append("geo-point names two fields: <lat>, <lng> (0009 E7)")
        else:
            for name in geo:
                column = rm.columns.field(name)
                if column is None or column.json_type != "number" or not column.required:
                    errors.append(f'geo-point field "{name}" is not a required number (0009 E7)')
    if any(key in rm.annotations for key in _SETTINGS) and fields is None:
        errors.append("a search setting sits on a read model without search-fields (0009 E9)")
    elif fields is not None:
        try:
            settings = search_settings(rm)
            if settings["prefix"] is not None and settings["prefix"] < 1:
                raise ValueError
            if settings["typos"] is not None:
                low, high = settings["typos"]
                if not 1 <= low <= high:
                    raise ValueError
            if rm.annotations.get("esdm-extensions.io/search-stemming", "off") not in ("off", "light"):
                raise ValueError
            if rm.annotations.get("esdm-extensions.io/search-second-spelling", "on") not in ("on", "off"):
                raise ValueError
            for name in settings["branches"] or []:
                if not rm.columns.has(name):
                    raise ValueError
        except (ValueError, TypeError):
            errors.append("a search setting has a value outside its form (0009 E9)")
    return errors


def _validate_query(query: Query, rm: ReadModel) -> list[str]:
    errors: list[str] = []
    params = parameters(query)
    names = set(params)
    used: set[str] = set()
    for constraint in query.constraints:
        try:
            node = parse(constraint.rule)
        except FeelError as error:
            errors.append(f"constraint {constraint.name}: {error} (0008 E1)")
            continue
        if not _is_selector(node):
            errors.append(f"constraint {constraint.name} is not a selector of 0008 section 2 (0008 E1)")
            continue
        for name in _free_names(node):
            if name != "row" and name not in names:
                errors.append(f'constraint {constraint.name} names "{name}", which is neither row nor a parameter (0008 E2)')
            used.add(name)
        for field in _row_fields(node):
            if not rm.columns.has(field):
                errors.append(f'constraint {constraint.name} names row.{field}, which the read model does not have (0008 E2)')
    sort = params.get("sort")
    for value in (sort or {}).get("enum", []):
        for part in str(value).split(","):
            name = part.lstrip("-")
            if name in ("relevance", "distance"):
                if part.startswith("-"):
                    errors.append(f'sort value "{value}" names -{name}, which is not allowed (0009 E5/E6)')
                if name == "relevance" and "q" not in names:
                    errors.append(f'sort value "{value}" names relevance, but the query declares no q (0009 E5)')
                if name == "distance" and ("near" not in names or geo_point(rm) is None):
                    errors.append(f'sort value "{value}" names distance without near and a geo-point (0009 E6)')
                continue
            column = rm.columns.field(name)
            if column is None or not column.required:
                errors.append(f'sort value "{value}" names "{name}", which is not a required field of the read model (0008 E3)')
    size = params.get("pageSize")
    if size is not None:
        if "maximum" not in size:
            errors.append("pageSize is declared without maximum (0008 E4)")
        elif "default" in size and size["default"] > size["maximum"]:
            errors.append("pageSize default is above its maximum (0008 E4)")
    if query.constraints:
        for name in names - used - set(RESERVED) - set(SEARCH_RESERVED):
            errors.append(f'parameter "{name}" is named by no constraint (0008 E5)')
    for name in RESERVED:
        if name not in params:
            continue
        if not query.result_is_list:
            errors.append(f'the one-row query declares the reserved parameter "{name}" (0008 E6)')
        expected = "string" if name == "sort" else "integer"
        if params[name].get("type") != expected:
            errors.append(f'reserved parameter "{name}" must be of type {expected} (0008 E6)')
    if "q" in params:
        if search_fields(rm) is None:
            errors.append("the query declares q, but its read model has no search fields (0009 E3)")
        if params["q"].get("type") != "string" or "maxLength" not in params["q"]:
            errors.append("q must be a string with a maxLength (0009 E3)")
    for field in facets(query):
        column = rm.columns.field(field)
        is_text = column is not None and (
            column.json_type == "string"
            or (column.json_type == "array" and column.element is not None and column.element.json_type == "string")
        )
        if not is_text:
            errors.append(f'facet "{field}" is not a string or list of strings of the read model (0009 E4)')
    if not query.result_is_list and ("q" in params or "near" in params or facets(query)):
        errors.append("a one-row query declares q or near, or carries facets (0009 E8)")
    return errors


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
    if query.result_is_list or query.constraints or not names:
        return None
    return names[0]


def _is_row(node: dict, rm: ReadModel) -> str | None:
    if node.get("t") == "path" and node["target"] == {"t": "id", "name": "row"}:
        column = rm.columns.field(node["property"])
        if column is not None and column.json_type == "string":
            return node["property"]
    return None


def _is_row_strings(node: dict, rm: ReadModel) -> str | None:
    """`row.f` where f is an array of strings."""
    if node.get("t") == "path" and node["target"] == {"t": "id", "name": "row"}:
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
        for constraint in query.constraints:
            node = parse(constraint.rule)
            if words_first:
                store = store_filter(node, rm, params)
                fields = [store[1]] if store and store[0] == "eq" else []
            else:
                fields = _row_fields(node)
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
    for constraint in query.constraints:
        node = parse(constraint.rule)
        names = sorted({n for n in _free_names(node) if n != "row"})
        fields = sorted(set(_row_fields(node)))
        expr = compile_to_python(node, lambda name: "row" if name == "row" else f"p[{name!r}]")[0]
        lines.append("        {")
        lines.append(f"            \"name\": {_literal(constraint.name)},")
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


def catalog_params(query: Query, rm: ReadModel | None) -> list[dict]:
    """0008 §5: each parameter with type, required, default, maximum and enum."""
    params = parameters(query)
    if query.result_is_list:
        params.setdefault("page", {"type": "integer", "minimum": 1, "default": 1})
        params.setdefault("pageSize", {"type": "integer", "minimum": 1, "maximum": 200, "default": 50})
    required = set(query.raw_parameters.get("required") or [])
    out = []
    for name, schema in params.items():
        entry = {"name": name, "type": schema.get("type", "string"), "required": name in required}
        for key in ("default", "maximum", "enum"):
            if key in schema:
                entry[key] = schema[key]
        out.append(entry)
    return out


def catalog_search(query: Query, rm: ReadModel | None) -> dict | None:
    if rm is None:
        return None
    fields = search_fields(rm)
    params = parameters(query)
    if fields is None or "q" not in params:
        if not facets(query) and "near" not in params:
            return None
    return {
        "fields": [{"name": f, "weight": w} for f, w in (fields or [])],
        "settings": {k.split("/")[-1]: v for k, v in rm.annotations.items() if k in _SETTINGS},
        "facets": facets(query),
        "near": "near" in params and geo_point(rm) is not None,
    }
