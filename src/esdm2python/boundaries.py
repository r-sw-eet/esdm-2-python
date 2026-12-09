"""Proposal 0007: dynamic consistency boundaries, generator side.

Validates each FEEL boundary and renders `shared/boundaries.py`, a copy of `runtime/boundaries.py` that
holds the boundaries of the model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .feel import ANY, FeelError, Scope, Type, compile_predicate, mismatch, read, reads_clock, schema_type, scope_of, union_scope
from .model import Aggregate, Boundary, BoundaryKey, Command, Event, Findings, Model

_SOURCE = (Path(__file__).resolve().parent / "runtime" / "boundaries.py").read_text()
_PLACE = "BOUNDARIES: list[Boundary] = []\n"
_RESERVED = ("event", "events", "type", "data", "item")
_TEXT = Type("string")


@dataclass(frozen=True)
class Comparison:
    field: str
    key: str | None
    literal: object = None


@dataclass
class BoundaryPlan:
    boundary: Boundary
    # Per consulted event the criteria in disjunctive normal form
    consults: list[tuple[Event, list[list[Comparison]]]] = field(default_factory=list)
    invariants: list[tuple[str, dict]] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.boundary.name


def active(model: Model) -> list[Boundary]:
    return [b for b in model.boundaries if b.feel]


def _commands(model: Model) -> list[tuple[Aggregate, Command]]:
    return [(aggregate, command) for aggregate in model.aggregates() for command in aggregate.commands]


def _is_bound(command: Command, boundary: Boundary) -> bool:
    return command.boundary == boundary.name and command.bounded_context == boundary.bounded_context


def _publishes(aggregate: Aggregate, command: Command, event: Event) -> bool:
    return event.name in command.publishes and aggregate.event(event.name) is event


def _comparison(node: dict, event: Event, keys: list[str]) -> Comparison:
    if node["t"] != "bin" or node["op"] != "=":
        raise FeelError('only "=" comparisons are allowed')
    sides = [node["l"], node["r"]]
    of_event = next((s for s in sides if s["t"] == "path" and s["target"]["t"] == "id" and s["target"]["name"] == "event"), None)
    if of_event is None:
        raise FeelError("a comparison needs event.<field> on one side")
    name, other = of_event["property"], next(s for s in sides if s is not of_event)
    if not event.data.has(name):
        raise FeelError(f'"{event.name}" has no data property "{name}"')
    if other["t"] == "id":
        if other["name"] not in keys:
            raise FeelError(f'"{other["name"]}" is not a key of identifiedBy')
        return Comparison(name, other["name"])
    if other["t"] in ("str", "num", "bool"):
        return Comparison(name, None, other["v"])
    raise FeelError("the other side must be a key or a literal")


def _alternatives(node: dict, event: Event, keys: list[str]) -> list[list[Comparison]]:
    if node["t"] == "or":
        return _alternatives(node["l"], event, keys) + _alternatives(node["r"], event, keys)
    if node["t"] == "and":
        return [[*a, *b] for a in _alternatives(node["l"], event, keys) for b in _alternatives(node["r"], event, keys)]
    return [[_comparison(node, event, keys)]]


# --- commands that are bound to a boundary (section 8) ---


def _given_type(command: Command, name: str, keys: tuple[BoundaryKey, ...]) -> Type:
    """The type of what gives a field of a free-standing event its value: the command, else the key of its name."""
    key = next((k for k in keys if k.name == name), None)
    given = command.data.field(name)
    if given is None and key is not None and key.source == "command-payload":
        given = command.data.field(key.field or "")
    return schema_type(given.schema) if given is not None else ANY if key is None else _TEXT


def bound_command_findings(model: Model) -> Findings:
    """Also for a boundary that is prose."""
    found = Findings()
    for aggregate, command in _commands(model):
        if command.boundary is None:
            continue

        def fail(code: str, message: str, name: str = command.name) -> None:
            found.errors.append(f'0007 {code}: command "{name}": {message}')

        boundary = next((b for b in model.boundaries if _is_bound(command, b)), None)
        if boundary is None:
            fail("E7", f'the boundary "{command.boundary}" does not exist in "{command.bounded_context}"')
            continue
        for key in [k for k in boundary.keys if k.source == "command-payload"]:
            source = command.data.field(key.field or "")
            if source is None:
                fail("E6", f'it has no "{key.field}" for the key "{key.name}"')
            elif not source.required and not source.has_default:
                fail("E6", f'"{key.field}" fills the key "{key.name}" and is not required')
        names = [key.name for key in boundary.keys]
        for event in filter(None, map(aggregate.event, command.publishes)):
            for data in event.data:
                given = command.data.field(data.name)
                if data.required and not data.has_default and data.name not in names \
                        and not (given is not None and (given.required or given.has_default)):
                    fail("E9", f'nothing fills the required "{data.name}" of "{event.name}"')
            for data in event.data:
                other = mismatch(_given_type(command, data.name, boundary.keys), schema_type(data.schema))
                if other is not None:
                    fail("E9", f'what fills "{data.name}" of "{event.name}" {other}')
    return found


# --- the boundary itself ---


def plan(boundary: Boundary, model: Model) -> tuple[BoundaryPlan | None, Findings]:
    """Resolves a boundary and runs the validation of 0007. A prose one gets no plan."""
    found, out = Findings(), BoundaryPlan(boundary)

    def fail(code: str, message: str) -> None:
        found.errors.append(f'0007 {code}: boundary "{boundary.name}": {message}')

    def warn(code: str, message: str) -> None:
        found.warnings.append(f'0007 {code}: boundary "{boundary.name}": {message}')

    if not boundary.feel:
        warn("W4", "its rules are prose, so it is not compiled and checks nothing")
        return None, found
    keys = [key.name for key in boundary.keys]
    for key in boundary.keys:
        if key.name in _RESERVED or "-" in key.name:
            fail("E3", f'key "{key.name}" cannot be used in FEEL')
        if key.source == "generated" and key.generator != "uuid":
            fail("E8", f'key "{key.name}" names the generator "{key.generator}", only "uuid" is known')
    types = _key_types(model, boundary)
    compared: set[str] = set()
    names: list[str] = []
    for consult in boundary.consults:
        if consult.event in names:
            fail("E4", f'event "{consult.event}" is consulted twice')
        names.append(consult.event)
        if consult.bounded_context != boundary.bounded_context:
            fail("E5", f'event "{consult.event}" lies in another bounded context')
        event = model.event(consult)
        if event is None:
            fail("E1", f'consulted event "{consult.event}" does not exist')
            continue
        fields = scope_of(event.data)
        node, errors = read(consult.criteria, {**dict.fromkeys(keys, ANY), **types, "event": Type("object", of=fields)},
                            "predicate")
        if node is not None:
            try:
                conjuncts = _alternatives(node, event, keys)
            except FeelError as error:
                errors = [str(error)]
        if node is None or errors:
            fail("E1", f'criteria of "{consult.event}": {", ".join(errors)}')
            continue
        for comparison in [c for conjunct in conjuncts for c in conjunct if c.key is not None]:
            compared.add(str(comparison.key))
            # A key is what it is compared with: the next criteria and the invariants see its type.
            types.setdefault(str(comparison.key), fields[comparison.field])
        out.consults.append((event, conjuncts))

    item = Type("object", of={"type": Type("string", values=tuple(names)),
                              "data": Type("object", of=union_scope(scope_of(event.data) for event, _ in out.consults))})
    scope = {**dict.fromkeys(keys, ANY), **types, "events": Type("list", item=item)}
    for invariant in boundary.invariants:
        node, errors = read(invariant.rule, scope, "predicate")
        for message in errors:
            fail("E2", f'invariant "{invariant.name}": {message}')
        if node is not None:
            out.invariants.append((invariant.name, node))
            if reads_clock(node):
                warn("W5", f'invariant "{invariant.name}" reads the clock, so time alone can break it')

    if not boundary.invariants:
        warn("W1", "no invariants, so it checks nothing")
    publishers = [command for event, _ in out.consults for aggregate, command in _commands(model)
                  if _publishes(aggregate, command, event)]
    for event, _ in out.consults:
        if not any(_publishes(aggregate, command, event) for aggregate, command in _commands(model)):
            warn("W2", f'no command publishes "{event.name}"')
    if any(command.boundary != boundary.name for command in publishers):
        for key in boundary.keys:
            if key.source == "command-payload" and key.name not in compared:
                warn("W3", f'key "{key.name}" appears in no criteria, so a command of an aggregate cannot fill it')
    return out, found


def _key_types(model: Model, boundary: Boundary) -> Scope:
    """What the keys are before any criteria: a text that is fixed or minted, or the field of a bound command."""
    scopes: list[Scope] = [{k.name: _TEXT for k in boundary.keys if k.source != "command-payload"}]
    for _, command in _commands(model):
        if _is_bound(command, boundary):
            fields = scope_of(command.data)
            scopes.append({k.name: fields[k.field] for k in boundary.keys if k.field is not None and k.field in fields})
    return union_scope(scopes)


def plans(model: Model) -> list[BoundaryPlan]:
    """The boundaries of a checked model."""
    return [found for boundary in model.boundaries if (found := plan(boundary, model)[0]) is not None]


def judges(found: BoundaryPlan, aggregate: Aggregate, command: Command) -> bool:
    """Whether every write of the command is checked against the boundary."""
    return _is_bound(command, found.boundary) or any(_publishes(aggregate, command, event) for event, _ in found.consults)


def allowed(planned: list[BoundaryPlan], aggregate: Aggregate, command: Command) -> dict[str, list[str]]:
    """Per boundary that judges the command the invariants that do not stop it while they are broken already."""
    named = {p.name: [name for name, _ in p.invariants if name in command.allowed_while_broken]
             for p in planned if command.allowed_while_broken and judges(p, aggregate, command)}
    return {name: names for name, names in named.items() if names}


# --- emission ---


def compile_rule(node: dict) -> str:
    """An invariant over `events` and the keys of its instance."""
    return compile_predicate(node, lambda name: "events" if name == "events" else f"keys[{name!r}]")


def _comparisons(conjunct: list[Comparison]) -> str:
    return "[" + ", ".join(f"Comparison({c.field!r}, {c.key!r}{'' if c.key else f', {c.literal!r}'})" for c in conjunct) + "]"


def module_source(model: Model) -> str:
    """`shared/boundaries.py`: Django-free, shared by both targets."""
    lines = ["BOUNDARIES: list[Boundary] = ["]
    for found in plans(model):
        fixed = {k.name: k.value for k in found.boundary.keys if k.source == "static"}
        lines += [
            "    Boundary(",
            f"        name={found.name!r},",
            f"        keys={tuple(k.name for k in found.boundary.keys)!r},",
            f"        fixed={fixed!r},",
            "        consults=[",
            *(f"            ({event.type!r}, {event.name!r}, [{', '.join(map(_comparisons, conjuncts))}]),"
              for event, conjuncts in found.consults),
            "        ],",
            "        invariants=[",
            *(f"            ({name!r}, lambda events, keys: {compile_rule(node)})," for name, node in found.invariants),
            "        ],",
            "    ),",
        ]
    return _SOURCE.replace(_PLACE, "\n".join([*lines, "]"]) + "\n")


ERRORS = '''

class ConcurrentWrite(DomainViolation):
    """Another write kept coming in between the boundary check and the append (0007 section 4)."""

    error_code = "CONCURRENT_WRITE"

    def __init__(self, command: str, boundary: str, attempts: int) -> None:
        self.command = command
        self.boundary = boundary
        super().__init__(f"{command} lost {attempts} concurrent writes on {boundary}")

    def details(self) -> dict:
        return {"errorCode": self.error_code, "command": self.command, "boundary": self.boundary}


def concurrent_write(command: str, boundary: str, attempts: int) -> ConcurrentWrite:
    return ConcurrentWrite(command, boundary, attempts)
'''
