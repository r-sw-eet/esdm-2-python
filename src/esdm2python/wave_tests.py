"""Emitted tests for proposals 0006-0010: pure tests (no database, no store) that each generated
app carries in `tests/`, so a model without GWT features still proves its compiled rules."""

from __future__ import annotations

from . import boundaries as b0007
from . import external as x0010
from . import process_managers as p0006
from . import queries as q0008
from .model import Model
from .names import snake, upper_const

_HEAD = [
    "from __future__ import annotations",
    "",
]


def _file(doc: str, lines: list[str]) -> str:
    return "\n".join([f'"""{doc}"""', "", *_HEAD, *lines]).rstrip("\n") + "\n"


_SAMPLE = {"integer": "1", "number": "1", "boolean": "true"}


def _required(query, params: dict) -> dict[str, list[str]]:
    """A request that carries every required parameter, with a value of its type."""
    out = {}
    for name in [str(r) for r in query.raw_parameters.get("required") or []]:
        schema = params.get(name) or {}
        kind = schema.get("type", "string")
        if kind == "array":
            kind = (schema.get("items") or {}).get("type", "string")
        value = str(schema["enum"][0]) if schema.get("enum") else _SAMPLE.get(kind, "x")
        out[name] = [value]
    return out


def queries(model: Model) -> str | None:
    blocks: list[str] = []
    for context in model.bounded_contexts:
        for query in context.queries:
            rm = context.read_model(query.read_model)
            if rm is None:
                continue
            const = f"SPEC_{upper_const(query.name)}"
            fn = snake(query.name)
            params = q0008.parameters(query)
            blocks += ["", ""] + q0008.spec_source(query, rm, const)
            blocks += [
                "",
                "",
                f"def test_{fn}_answers_an_envelope():",
                "    # catches a bare array or a missing total on an empty read model",
                f"    status, body = run({const}, [], {_required(query, params)!r})",
                "    assert status == 200",
                '    assert body["items"] == [] and body["total"] == 0',
                "",
                "",
                f"def test_{fn}_refuses_an_unknown_parameter():",
                "    # catches a key that is not a parameter being ignored instead of refused",
                f'    status, body = run({const}, [], {{"no-such-parameter": ["x"]}})',
                "    assert status == 400",
                '    assert body["details"]["errorCode"] == "UNKNOWN_PARAMETER"',
                f'    assert body["details"]["query"] == {query.name!r}',
            ]
            page_size = params.get("pageSize") if isinstance(params, dict) else None
            maximum = (page_size or {}).get("maximum") if isinstance(page_size, dict) else None
            if maximum is not None:
                blocks += [
                    "",
                    "",
                    f"def test_{fn}_refuses_a_page_size_above_the_maximum():",
                    "    # catches an unchecked pageSize, which would let one request read the whole model",
                    f'    status, body = run({const}, [], {{"pageSize": ["{maximum + 1}"]}})',
                    "    assert status == 400",
                    f'    assert body["message"] == "pageSize must be at most {maximum}"',
                ]
    if not blocks:
        return None
    return _file("Query parameters and search (proposals 0008, 0009) over the generated specs.",
                 ["from shared.query import run", *blocks])


def boundaries(model: Model) -> str | None:
    lines: list[str] = []
    for index, boundary in enumerate(b0007.active(model)):
        for consult in boundary.consults:
            aggregate = model.aggregate(consult.bounded_context, consult.aggregate)
            event = aggregate.event(consult.event) if aggregate else None
            if event is None:
                continue
            data = {f.name: f"v-{f.name}" for f in event.data}
            name = snake(f"{boundary.name}-{consult.event}")
            lines += [
                "",
                "",
                f"def test_{name}_is_planned_by_its_keys():",
                "    # catches a write that touches no instance, so the invariant would never run",
                f"    planned = boundaries.plan([({consult.event!r}, {data!r})])",
                f"    mine = [keys for boundary, keys in planned if boundary is boundaries.BOUNDARIES[{index}]]",
                "    assert mine and all(str(value).startswith('v-') for value in mine[0].values())",
                "",
                "",
                f"def test_{name}_selector_refuses_a_quote():",
                "    # catches a key spliced into EventQL unquoted",
                f"    keys = boundaries.plan([({consult.event!r}, {data!r})])[0][1]",
                "    with pytest.raises(ValueError):",
                f"        boundaries.selector(boundaries.BOUNDARIES[{index}], {{k: \"x' OR '\" for k in keys}})",
            ]
    if not lines:
        return None
    return _file("Dynamic consistency boundaries (proposal 0007): the compiled selectors.",
                 ["import pytest", "", "from shared import boundaries", *lines])


def process_managers(model: Model) -> str | None:
    lines: list[str] = []
    for index, pm in enumerate(p0006.active(model)):
        start = pm.starts_when[0] if pm.starts_when else None
        if start is None:
            continue
        name = snake(pm.name)
        lines += [
            "",
            "",
            f"def test_{name}_starts_once_per_position():",
            "    # catches a redelivered start event creating or changing the instance a second time",
            f"    definition, store = DEFINITIONS[{index}], Store()",
            f"    event = {{'position': 7, 'name': {start.event!r}, 'data': {{{pm.correlation_field!r}: 'k1'}}, 'time': NOW}}",
            "    pm_engine.on_event(definition, store, event)",
            "    first = dict(store.rows['k1'])",
            "    pm_engine.on_event(definition, store, event)",
            "    assert store.rows['k1'] == first and first['position'] == 7",
            "",
            "",
            f"def test_{name}_ignores_an_event_without_a_live_instance():",
            "    # catches a non-start event creating an instance",
            f"    definition, store = DEFINITIONS[{index}], Store()",
            "    others = [e for e in definition.feed if e not in definition.starts]",
            "    for position, other in enumerate(others, 1):",
            f"        pm_engine.on_event(definition, store, {{'position': position, 'name': other, "
            f"'data': {{{pm.correlation_field!r}: 'k2'}}, 'time': NOW}})",
            "    assert store.rows == {}",
        ]
    if not lines:
        return None
    return _file("Process managers (proposal 0006): the generated definitions on the engine.", [
        "import datetime as dt",
        "",
        "from process_managers import DEFINITIONS",
        "from shared import pm_engine",
        "",
        "NOW = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)",
        "",
        "",
        "class Store(pm_engine.RecordWrites):",
        "    def __init__(self):",
        "        self.rows = {}",
        "",
        "    def load(self, key):",
        "        return dict(self.rows[key]) if key in self.rows else None",
        "",
        "    def save(self, record):",
        "        self.rows[record['_id']] = record",
        "",
        "    def live(self):",
        "        return [dict(r) for r in self.rows.values() if not r['retired']]",
        "",
        "    def with_outbox(self):",
        "        return [dict(r) for r in self.rows.values() if r['outbox']]",
        *lines,
    ])


def external(model: Model) -> str | None:
    if not x0010.active(model):
        return None
    lines = [
        "import hashlib",
        "import hmac",
        "",
        "import pytest",
        "",
        "from shared import external",
    ]
    for system, doc in model.inbound.items():
        for route_name, route in (doc.get("routes") or {}).items():
            token = route.get("token") or {}
            name = snake(route_name)
            if token.get("kind") == "hmac":
                lines += [
                    "",
                    "",
                    f"def test_{name}_checks_the_signature(monkeypatch):",
                    "    # catches a route that accepts an unsigned or wrongly signed call",
                    f"    monkeypatch.setenv({token.get('env')!r}, 'test-secret')",
                    "    raw = b'{}'",
                    "    good = hmac.new(b'test-secret', raw, hashlib.sha256).hexdigest()",
                    f"    assert external.signature_ok('hmac', {token.get('env')!r}, good, raw)",
                    f"    assert not external.signature_ok('hmac', {token.get('env')!r}, None, raw)",
                    f"    assert not external.signature_ok('hmac', {token.get('env')!r}, good, raw + b' ')",
                ]
            lines += [
                "",
                "",
                f"def test_{name}_maps_only_the_command_fields():",
                "    # catches the request body passed through unmapped",
                f"    route = next(r for r in external.ROUTES if r['name'] == {route_name!r})",
                "    assert 'not-a-field' not in route['payload']({'not-a-field': 1})",
            ]
    for system in model.external_systems:
        calls = (model.outbound.get(system.name) or {}).get("calls") or {}
        routes = {r.get("capability") for r in ((model.inbound.get(system.name) or {}).get("routes") or {}).values()}
        for capability in system.capabilities:
            if capability in calls or capability in routes:
                continue
            lines += [
                "",
                "",
                f"def test_{snake(capability)}_is_a_throwing_stub():",
                "    # catches an unwired capability that silently does nothing (0010 W1)",
                "    with pytest.raises(external.NotWired):",
                f"        external.{snake(capability)}()",
            ]
    if not any("pytest." in line for line in lines):
        lines = [line for line in lines if line != "import pytest"]
    return _file("External systems (proposal 0010): token checks, payload mappings and stubs.", lines)


def emit(model: Model, project) -> None:
    for name, source in (
        ("test_queries.py", queries(model)),
        ("test_boundaries.py", boundaries(model)),
        ("test_process_managers.py", process_managers(model)),
        ("test_external.py", external(model)),
    ):
        if source is not None:
            project.add(f"tests/{name}", source)
