"""Proposal 0007: dynamic consistency boundaries, generator side.

Validates each boundary (criteria are selectors, invariants are FEEL over `events` and the
keys) and renders `shared/boundaries.py`: the compiled selectors and invariants plus the
store-neutral steps of 0007 §3/§4 (which instances a write touches, what the check sees).
The store-specific part (the lock on PostgreSQL, the bounded EventQL precondition on
EventSourcingDB) stays in each adapter's application service.
"""

from __future__ import annotations

import json

from .feel import FeelError, compile_to_python, parse, type_errors
from .model import Boundary, Event, Model
from .names import camel

_FORBIDDEN_KEYS = {"event", "events", "type", "data"}


def active(model: Model) -> list[Boundary]:
    """Boundaries this generator compiles: FEEL strings only (prose ones are skipped, 0007 §7)."""
    return [b for b in model.boundaries if b.feel]


def warnings(model: Model) -> list[str]:
    out = [f"boundary {b.name}: its rules are prose, so it is skipped (0007 §7)" for b in model.boundaries if not b.feel]
    published = {(c.bounded_context, c.aggregate, e) for a in model.aggregates() for c in a.commands for e in c.publishes}
    for boundary in active(model):
        if not boundary.invariants:
            out.append(f"boundary {boundary.name}: no invariants, it checks nothing (0007 W1)")
        for consult in boundary.consults:
            if (consult.bounded_context, consult.aggregate, consult.event) not in published:
                out.append(f'boundary {boundary.name}: no command publishes "{consult.event}" (0007 W2)')
        named = set()
        for consult in boundary.consults:
            event = _consulted_event(model, consult)
            if event is None:
                continue
            try:
                named |= {key for key, _ in _pairs(parse(consult.criteria), [], {k.name for k in boundary.keys},
                                                   {f.name for f in event.data})}
            except FeelError:
                continue
        for key in boundary.keys:
            if key.name not in named:
                out.append(f'boundary {boundary.name}: key "{key.name}" appears in no criteria (0007 W3)')
    return out


def _field(schema, name: str):
    return next((f for f in schema if f.name == name), None)


def _guarded_commands(model: Model, boundary: Boundary) -> list:
    """The commands that publish an event the boundary consults."""
    consulted = {(c.bounded_context, c.aggregate, c.event) for c in boundary.consults}
    return [c for a in model.aggregates() for c in a.commands
            if any((c.bounded_context, c.aggregate, e) in consulted for e in c.publishes)]


def _bound_commands(model: Model, boundary: Boundary) -> list:
    """The commands scoped to the boundary itself."""
    return [c for a in model.aggregates() for c in a.commands
            if c.bounded_context == boundary.bounded_context and c.aggregate == boundary.name]


def key_types(model: Model, boundary: Boundary, pairs: list[tuple[str, object]]) -> dict[str, str]:
    """The type of each key (0007 section 3): the consulted event's field it is compared with in a
    criteria, else the payload field of a guarded or bound command; never the boundary's own name."""
    types: dict[str, str] = {}
    for key, field in pairs:
        types.setdefault(key, field.json_type)
    for key in boundary.keys:
        if key.field is None:
            continue
        for command in _guarded_commands(model, boundary) + _bound_commands(model, boundary):
            found = _field(command.data, key.field)
            if found is not None:
                types.setdefault(key.name, found.json_type)
    return types


def _consulted_event(model: Model, consult) -> Event | None:
    aggregate = model.aggregate(consult.bounded_context, consult.aggregate)
    return aggregate.event(consult.event) if aggregate is not None else None


def _pairs(node: dict, errors: list[str], keys: set[str], fields: set[str]) -> list[tuple[str, str]]:
    """The (key, field) pairs of a selector, `event.<field> = <key>`; anything else is E1."""
    t = node.get("t")
    if t in ("and", "or"):
        return _pairs(node["l"], errors, keys, fields) + _pairs(node["r"], errors, keys, fields)
    if t == "bin" and node["op"] == "=":
        left, right = node["l"], node["r"]
        if right.get("t") == "path":
            left, right = right, left
        if left.get("t") != "path" or left["target"].get("t") != "id" or left["target"]["name"] != "event":
            errors.append("a criteria comparison must read event.<field> (0007 E1)")
            return []
        field = left["property"]
        if field not in fields:
            errors.append(f'criteria reads event.{field}, which the consulted event does not declare (0007 E1)')
        if right.get("t") == "id":
            if right["name"] not in keys:
                errors.append(f'criteria names "{right["name"]}", which identifiedBy does not declare (0007 E1)')
                return []
            return [(right["name"], field)]
        if right.get("t") in ("str", "num", "bool"):
            return []
        errors.append("a criteria compares event.<field> with a key or a literal only (0007 E1)")
        return []
    errors.append("a criteria may use =, and, or and parentheses only (0007 E1)")
    return []


def validate(model: Model) -> list[str]:
    errors: list[str] = []
    for boundary in active(model):
        keys = {k.name for k in boundary.keys}
        for key in keys:
            if key in _FORBIDDEN_KEYS or "-" in key:
                errors.append(f'{boundary.name}: key "{key}" cannot be named in FEEL (0007 E3)')
        names = [c.event for c in boundary.consults]
        for name in sorted({n for n in names if names.count(n) > 1}):
            errors.append(f'{boundary.name}: two consults name the event "{name}" (0007 E4)')
        compared: list[tuple[str, object]] = []
        for consult in boundary.consults:
            if consult.bounded_context != boundary.bounded_context:
                errors.append(f"{boundary.name}: consults {consult.event} of another bounded context (0007 E5)")
            event = _consulted_event(model, consult)
            if event is None:
                errors.append(f"{boundary.name}: consults the unknown event {consult.aggregate}/{consult.event}")
                continue
            try:
                pairs = _pairs(parse(consult.criteria), errors, keys, {f.name for f in event.data})
                compared += [(key, _field(event.data, field)) for key, field in pairs if _field(event.data, field)]
            except FeelError as error:
                errors.append(f"{boundary.name}: criteria of {consult.event}: {error} (0007 E1)")
        types = key_types(model, boundary, compared)
        for invariant in boundary.invariants:
            try:
                node = parse(invariant.rule)
            except FeelError as error:
                errors.append(f"{boundary.name}: invariant {invariant.name}: {error} (0007 E2)")
                continue
            for name in _free_ids(node):
                if name not in keys | {"events"}:
                    errors.append(f'{boundary.name}: invariant {invariant.name} names "{name}" (0007 E2)')
            errors += [f"{boundary.name}: invariant {invariant.name}: {e} (0007 E2)" for e in type_errors(node, types)]
        for key in boundary.keys:
            if key.source != "command-payload" or key.field is None:
                continue
            for command in _bound_commands(model, boundary):
                if _field(command.data, key.field) is None:
                    errors.append(f'{boundary.name}: command "{command.name}" lacks "{key.field}" (0007 E6)')
    return [f"boundary {e}" for e in errors]


def _free_ids(node, scope: frozenset = frozenset()) -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        t = node.get("t")
        if t == "id":
            return [] if node["name"] in scope else [node["name"]]
        if t == "filter":
            # inside the brackets, type and data are the item's own entries
            return _free_ids(node["target"], scope) + _free_ids(node["cond"], scope | {"type", "data", "item"})
        if t == "quant":
            return _free_ids(node["collection"], scope) + _free_ids(node["predicate"], scope | {node["variable"]})
        if t == "path":
            return _free_ids(node["target"], scope)
        for value in node.values():
            found += _free_ids(value, scope)
    elif isinstance(node, (list, tuple)):
        for value in node:
            found += _free_ids(value, scope)
    return found


def consulted_events(model: Model) -> set[tuple[str, str, str]]:
    return {(c.bounded_context, c.aggregate, c.event) for b in active(model) for c in b.consults}


def _eventql(node: dict) -> str:
    """A selector as a Python expression that builds its EventQL text from `keys`."""
    t = node["t"]
    if t in ("and", "or"):
        word = "AND" if t == "and" else "OR"
        return f'"(" + {_eventql(node["l"])} + " {word} " + {_eventql(node["r"])} + ")"'
    left, right = node["l"], node["r"]
    if right.get("t") == "path":
        left, right = right, left
    path = f"e.data.payload.{camel(left['property'])} == "
    if right["t"] == "id":
        return f'"{path}" + quote(keys[{right["name"]!r}])'
    if right["t"] == "str":
        return json.dumps(path + "'" + right["v"].replace("'", "") + "'")
    return json.dumps(path + json.dumps(right["v"]))


def _narrow_tree(node: dict, event) -> dict:
    """The criteria's `event.<field> = <key>` comparisons under AND and OR, for a store that
    narrows the consulted rows before the check: anything else matches every row."""
    kind = node.get("t")
    if kind in ("and", "or"):
        return {"t": kind, "l": _narrow_tree(node["l"], event), "r": _narrow_tree(node["r"], event)}
    if kind != "bin" or node.get("op") != "=":
        return {"t": "any"}
    left, right = node["l"], node["r"]
    if right.get("t") == "path":
        left, right = right, left
    target = left.get("target") or {}
    if left.get("t") != "path" or target.get("t") != "id" or target.get("name") != "event" or right.get("t") != "id":
        return {"t": "any"}
    if not event.data.has(left["property"]):
        return {"t": "any"}
    return {"t": "eq", "field": camel(left["property"]), "key": right["name"]}


def module_source(model: Model) -> str:
    """`shared/boundaries.py`: Django-free, shared by both targets."""
    lines = [
        '"""Dynamic consistency boundaries (proposal 0007): one rule across the events of many',
        "records. `plan` names the instances a write touches, `check` evaluates the invariants",
        "over what the store holds plus the new events. The application service takes the read",
        'position, reads and appends; this module never talks to a store."""',
        "",
        "from __future__ import annotations",
        "",
        "import re",
        "",
        "from shared.errors import concurrent_write, invariant_violation",
        "",
        r'''_SAFE = re.compile(r"^[^'\\\x00-\x1f]*$")''',
        "",
        "",
        "def quote(value) -> str:",
        '    """An EventQL string literal; a value that cannot be quoted safely is refused, never spliced."""',
        "    text = str(value)",
        "    if not _SAFE.match(text):",
        '        raise ValueError("a boundary key holds a character that cannot be quoted for EventQL")',
        "    return \"'\" + text + \"'\"",
        "",
        "",
        "BOUNDARIES = [",
    ]
    for boundary in active(model):
        lines.append("    {")
        lines.append(f'        "name": {boundary.name!r},')
        lines.append('        "consults": {')
        for consult in boundary.consults:
            event = _consulted_event(model, consult)
            node = parse(consult.criteria)
            pairs = _pairs(node, [], {k.name for k in boundary.keys}, {f.name for f in event.data})
            test = compile_to_python(
                node,
                lambda name: "data" if name == "event" else f"keys[{name!r}]",
            )[0]
            lines.append(f"            {consult.event!r}: {{")
            lines.append(f'                "type": {event.type!r},')
            lines.append(f'                "pairs": {pairs!r},')
            lines.append(f'                "narrow": {_narrow_tree(node, event)!r},')
            lines.append(f'                "test": lambda data, keys: {test},')
            lines.append(f'                "eventql": lambda keys: {_eventql(node)},')
            lines.append("            },")
        lines.append("        },")
        lines.append('        "invariants": [')
        for invariant in boundary.invariants:
            expr = compile_to_python(
                parse(invariant.rule),
                lambda name: "events" if name == "events" else f"keys[{name!r}]",
            )[0]
            lines.append(f"            ({invariant.name!r}, lambda events, keys: {expr}),")
        lines.append("        ],")
        lines.append("    },")
    lines.append("]")
    lines += [
        "",
        "EVENT_TYPES = {",
        *sorted({
            f"    {_consulted_event(model, c).type!r}: {c.event!r},"
            for b in active(model)
            for c in b.consults
        }),
        "}",
        "",
        "",
        "def _instances(consult: dict, data: dict) -> list[dict]:",
        '    """0007 §3: each `event.<field> = <key>` comparison gives that key the event\'s value."""',
        "    by_key: dict[str, list] = {}",
        "    for key, field in consult[\"pairs\"]:",
        "        if data.get(field) is not None:",
        "            by_key.setdefault(key, []).append(data[field])",
        "    combos = [{}]",
        "    for key, values in by_key.items():",
        "        combos = [{**combo, key: value} for combo in combos for value in dict.fromkeys(values)]",
        "    return [combo for combo in combos if combo and consult[\"test\"](data, combo)]",
        "",
        "",
        "def plan(new_events: list[tuple[str, dict]]) -> list[tuple[dict, dict]]:",
        '    """The (boundary, keys) instances that a write of these (event name, data) pairs touches."""',
        "    out: list[tuple[dict, dict]] = []",
        "    for boundary in BOUNDARIES:",
        "        for name, data in new_events:",
        "            consult = boundary[\"consults\"].get(name)",
        "            if consult is None:",
        "                continue",
        "            for keys in _instances(consult, data):",
        "                if (boundary, keys) not in out:",
        "                    out.append((boundary, keys))",
        "    return out",
        "",
        "",
        "def belongs(boundary: dict, keys: dict, name: str, data: dict) -> bool:",
        "    consult = boundary[\"consults\"].get(name)",
        "    try:",
        "        return consult is not None and consult[\"test\"](data, keys) is True",
        "    except (TypeError, KeyError):",
        "        return False",
        "",
        "",
        "def check(command: str, boundary: dict, keys: dict, history: list[tuple[str, dict]], new_events: list[tuple[str, dict]]) -> None:",
        '    """Raise InvariantViolation unless every invariant holds over the history plus the new events."""',
        "    events = [",
        "        {\"type\": name, \"data\": data}",
        "        for name, data in [*history, *new_events]",
        "        if belongs(boundary, keys, name, data)",
        "    ]",
        "    for invariant, rule in boundary[\"invariants\"]:",
        "        try:",
        "            holds = rule(events, keys) is True",
        "        except (TypeError, KeyError, ValueError):",
        "            holds = False",
        "        if not holds:",
        "            raise refuse(command, boundary, invariant)",
        "",
        "",
        "def refuse(command: str, boundary: dict, invariant: str | None = None):",
        '    """The refusal of a write on a boundary: an invariant it breaks, else a lost race."""',
        "    if invariant:",
        "        return invariant_violation(command, boundary[\"name\"], invariant)",
        "    return concurrent_write(command, boundary[\"name\"])",
        "",
        "",
        "def lock_name(boundary: dict, keys: dict) -> str:",
        "    return boundary[\"name\"] + \"|\" + \"|\".join(f\"{k}={keys[k]}\" for k in sorted(keys))",
        "",
        "",
        "def selector(boundary: dict, keys: dict) -> str:",
        '    """The EventQL condition that finds this instance\'s consulted events."""',
        "    parts = [",
        "        f\"(e.type == {quote(consult['type'])} AND {consult['eventql'](keys)})\"",
        "        for consult in boundary[\"consults\"].values()",
        "    ]",
        "    return \"(\" + \" OR \".join(parts) + \")\"",
    ]
    return "\n".join(lines) + "\n"


ERRORS = '''

class InvariantViolation(DomainViolation):
    """A write would break an invariant of a dynamic consistency boundary (0007)."""

    error_code = "INVARIANT_VIOLATION"

    def __init__(self, command: str, boundary: str, invariant: str) -> None:
        self.command = command
        self.boundary = boundary
        self.invariant = invariant
        super().__init__(f"{command} breaks {invariant} of {boundary}")

    def details(self) -> dict:
        return {"errorCode": self.error_code, "command": self.command, "boundary": self.boundary, "invariant": self.invariant}


class ConcurrentWrite(DomainViolation):
    """Another write kept coming in between the boundary check and the append (0007 §4 step 6)."""

    error_code = "CONCURRENT_WRITE"

    def __init__(self, command: str, boundary: str) -> None:
        self.command = command
        self.boundary = boundary
        super().__init__(f"{command} lost 3 concurrent writes on {boundary}")

    def details(self) -> dict:
        return {"errorCode": self.error_code, "command": self.command, "boundary": self.boundary}


def invariant_violation(command: str, boundary: str, invariant: str) -> InvariantViolation:
    return InvariantViolation(command, boundary, invariant)


def concurrent_write(command: str, boundary: str) -> ConcurrentWrite:
    return ConcurrentWrite(command, boundary)
'''
