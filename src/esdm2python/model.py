"""The stack-neutral ESDM model: typed nodes, the YAML loader, and the factory.

`load_directory` reads a dir of multi-doc ESDM YAML into raw dicts; `create_model`
groups them by `kind` and wires the cross-references into a `Model`. Nothing here
knows about Django — that lives in the adapter. Mirrors the model layer of
`esdm-2-symfony/src/Model` and `esdm-2-nimbus/src/model`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

import yaml

from .lifecycle import Lifecycle


class _EsdmYamlLoader(yaml.SafeLoader):
    """SafeLoader with YAML 1.2 booleans: `on`/`off`/`yes`/`no` stay strings.

    PyYAML defaults to YAML 1.1, where `on:` (as in a state-machine transition
    `{on: task-added, ...}`) parses as the boolean key `True`. The PHP/TS siblings
    use 1.2 parsers and never hit this, so we match them.
    """


_EsdmYamlLoader.yaml_implicit_resolvers = {
    ch: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:bool"]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_EsdmYamlLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"),
)

# --- defensive coercion (odd YAML degrades instead of throwing) --------------


def _record(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _listy(value: Any) -> list:
    if isinstance(value, list):
        return value
    return [] if value is None else [value]


MAPPING_ANNOTATION = "esdm-extensions.io/mapping"
LANG_ANNOTATION = "esdm-extensions.io/lang"


def _annotation(doc: dict, key: str) -> Any:
    return _record(_record(doc.get("metadata")).get("annotations")).get(key)


def _annotations(doc: dict) -> dict[str, str]:
    return {str(k): str(v) for k, v in _record(_record(doc.get("metadata")).get("annotations")).items()}


def is_feel_document(doc: dict) -> bool:
    """0002's document switch: the rule strings of this document are FEEL."""
    return str(_annotation(doc, LANG_ANNOTATION) or "").strip().lower() == "feel"


def feel_source(text: Any, document_is_feel: bool) -> str | None:
    """The FEEL source of a rule string, or None when it is prose (0002: a `feel:` prefix opts one string in)."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if stripped.startswith("feel:"):
        return stripped[len("feel:"):].strip()
    return stripped if document_is_feel else None


# --- schema ------------------------------------------------------------------


@dataclass(frozen=True)
class Field:
    name: str
    json_type: str
    required: bool
    default: Any
    has_default: bool
    is_identity: bool = False
    # An object's `properties` and an array's `items`. Both used to be discarded, which is why
    # FEEL could not bind a path or a collection element - the parser was never the obstacle.
    nested: tuple["Field", ...] = ()
    element: "Field | None" = None
    format: str | None = None

    def with_identity(self, is_identity: bool) -> "Field":
        return Field(
            self.name, self.json_type, self.required,
            self.default, self.has_default, is_identity,
            self.nested, self.element, self.format,
        )

    def property_named(self, property_name: str) -> "Field | None":
        """The field reached by `a.b`, or None when this field has no such property."""
        return next((f for f in self.nested if f.name == property_name), None)

    @property
    def is_collection(self) -> bool:
        return self.json_type == "array"


@dataclass(frozen=True)
class Schema:
    fields: tuple[Field, ...] = ()

    def __iter__(self) -> Iterator[Field]:
        return iter(self.fields)

    def field(self, name: str) -> Field | None:
        return next((f for f in self.fields if f.name == name), None)

    def has(self, name: str) -> bool:
        return self.field(name) is not None

    @staticmethod
    def from_raw(raw: Any) -> "Schema":
        raw = _record(raw)
        required = set(_listy(raw.get("required")))
        props = _record(raw.get("properties"))
        fields = []
        for name, spec in props.items():
            fields.append(_build_field(str(name), spec, name in required))
        return Schema(tuple(fields))


def _build_field(name: str, spec: Any, required: bool) -> Field:
    """Keeps an object's own properties and an array's element, which FEEL needs to bind against."""
    spec = _record(spec)
    json_type = str(spec.get("type", "mixed"))
    nested: tuple[Field, ...] = ()
    element: Field | None = None

    if json_type == "object":
        inner_required = set(_listy(spec.get("required")))
        nested = tuple(
            _build_field(str(n), d, n in inner_required) for n, d in _record(spec.get("properties")).items()
        )
    if json_type == "array" and spec.get("items") is not None:
        element = _build_field("item", spec.get("items"), True)

    return Field(
        name=name,
        json_type=json_type,
        required=required,
        default=spec.get("default"),
        has_default="default" in spec,
        nested=nested,
        element=element,
        format=str(spec["format"]) if spec.get("format") else None,
    )


def _schema_with_identity(schema: Schema, identity_field: str) -> Schema:
    return Schema(tuple(f.with_identity(f.name == identity_field) for f in schema))


# --- state machine (0001) ----------------------------------------------------


@dataclass(frozen=True)
class State:
    name: str
    final: bool = False


@dataclass(frozen=True)
class Transition:
    event: str
    to: str


@dataclass(frozen=True)
class Admit:
    command: str
    from_states: tuple[str, ...]
    when: str | None = None


@dataclass(frozen=True)
class StateMachine:
    initial: str
    states: tuple[State, ...]
    transitions: tuple[Transition, ...]
    admits: tuple[Admit, ...]

    def transition_target(self, event: str) -> str | None:
        return next((t.to for t in self.transitions if t.event == event), None)

    def admit_for(self, command: str) -> Admit | None:
        return next((a for a in self.admits if a.command == command), None)

    def state(self, name: str) -> State | None:
        return next((s for s in self.states if s.name == name), None)

    def admitting_states(self) -> tuple[str, ...]:
        seen: list[str] = []
        for admit in self.admits:
            for state in admit.from_states:
                if state not in seen:
                    seen.append(state)
        return tuple(seen)


# --- domain nodes ------------------------------------------------------------


@dataclass
class Event:
    name: str
    domain: str
    bounded_context: str
    aggregate: str
    data: Schema
    lifecycle: Lifecycle
    type: str


@dataclass
class Command:
    name: str
    domain: str
    bounded_context: str
    aggregate: str
    data: Schema
    publishes: tuple[str, ...]
    lifecycle: Lifecycle

    def primary_event(self) -> str | None:
        return self.publishes[0] if self.publishes else None


@dataclass
class Aggregate:
    name: str
    domain: str
    bounded_context: str
    identity_field: str
    state: Schema
    events: list[Event] = field(default_factory=list)
    commands: list[Command] = field(default_factory=list)
    state_machine: StateMachine | None = None

    def non_identity_state(self) -> list[Field]:
        return [f for f in self.state if not f.is_identity]

    def event(self, name: str) -> Event | None:
        return next((e for e in self.events if e.name == name), None)

    def create_command(self) -> Command | None:
        create = next((c for c in self.commands if c.lifecycle is Lifecycle.CREATE), None)
        return create or (self.commands[0] if self.commands else None)


@dataclass
class Projection:
    aggregate: str
    event: str
    rule: str | None


@dataclass
class ReadModel:
    name: str
    domain: str
    bounded_context: str
    paradigm: str | None
    columns: Schema
    projections: list[Projection] = field(default_factory=list)
    annotations: dict[str, str] = field(default_factory=dict)

    def primary_key(self) -> str:
        identity = next((c for c in self.columns if c.is_identity), None)
        if identity is not None:
            return identity.name
        return self.columns.fields[0].name if self.columns.fields else "id"

    def projects_event(self, event: str) -> bool:
        return any(p.event == event for p in self.projections)


@dataclass(frozen=True)
class Constraint:
    name: str
    rule: str


@dataclass
class Query:
    name: str
    domain: str
    bounded_context: str
    read_model: str
    parameters: Schema
    # 0008: the raw JSON Schema of `parameters` (enum, minimum, maximum, maxLength live here)
    raw_parameters: dict = field(default_factory=dict)
    constraints: tuple[Constraint, ...] = ()
    annotations: dict[str, str] = field(default_factory=dict)
    feel: bool = False
    result_is_list: bool = True
    paradigm: str | None = None

    def is_get(self) -> bool:
        return not self.result_is_list


@dataclass
class BoundedContext:
    name: str
    domain: str
    aggregates: list[Aggregate] = field(default_factory=list)
    read_models: list[ReadModel] = field(default_factory=list)
    queries: list[Query] = field(default_factory=list)

    def read_model(self, name: str) -> ReadModel | None:
        return next((r for r in self.read_models if r.name == name), None)


@dataclass(frozen=True)
class Policy:
    """A stateless reaction: one handled event dispatches one emitted command."""

    name: str
    domain: str
    handle_context: str
    handle_aggregate: str
    handle_event: str
    emit_context: str
    emit_aggregate: str
    emit_command: str
    # Raw `esdm-extensions.io/mapping` (proposal 0005); empty = the default convention.
    mapping: str = ""


@dataclass(frozen=True)
class BoundaryKey:
    name: str
    source: str
    field: str | None


@dataclass(frozen=True)
class Consult:
    bounded_context: str
    aggregate: str
    event: str
    criteria: str


@dataclass(frozen=True)
class NamedRule:
    name: str
    rule: str


@dataclass(frozen=True)
class Boundary:
    """A dynamic consistency boundary (0007): a rule across the events of many records."""

    name: str
    domain: str
    bounded_context: str
    keys: tuple[BoundaryKey, ...]
    consults: tuple[Consult, ...]
    invariants: tuple[NamedRule, ...]
    feel: bool


@dataclass(frozen=True)
class EventRef:
    bounded_context: str
    aggregate: str
    event: str


@dataclass(frozen=True)
class CommandRef:
    bounded_context: str
    aggregate: str
    command: str


@dataclass(frozen=True)
class Timer:
    name: str
    after_value: int | None = None
    after_unit: str | None = None
    at: str | None = None


@dataclass(frozen=True)
class Reaction:
    event: EventRef | None
    timer: str | None
    rule: str
    set_timers: tuple[str, ...]
    cancel_timers: tuple[str, ...]
    emits: tuple[CommandRef, ...]


@dataclass(frozen=True)
class ProcessManager:
    """A process manager (0006): correlated instances, timers and FEEL reactions."""

    name: str
    domain: str
    delivery: str
    idempotency_owner: str
    correlation_field: str
    state: Schema
    starts_when: tuple[EventRef, ...]
    ends_when: tuple[NamedRule, ...]
    timers: tuple[Timer, ...]
    reactions: tuple[Reaction, ...]
    feel: bool


@dataclass(frozen=True)
class ExternalSystem:
    name: str
    direction: str
    category: str
    capabilities: tuple[str, ...]


@dataclass(frozen=True)
class SideEffect:
    type: str
    external_system: str | None
    rule: str


@dataclass(frozen=True)
class EventHandler:
    name: str
    delivery: str
    handles: tuple[EventRef, ...]
    side_effects: tuple[SideEffect, ...]


@dataclass(frozen=True)
class EventExample:
    event: str
    data: dict


@dataclass(frozen=True)
class Scenario:
    name: str
    given: tuple[EventExample, ...]
    command_name: str
    command_data: dict
    then_events: tuple[EventExample, ...]
    rejection_reason: str | None

    def is_rejection(self) -> bool:
        return self.rejection_reason is not None


@dataclass(frozen=True)
class Feature:
    name: str
    domain: str
    bounded_context: str
    aggregate: str
    scenarios: tuple[Scenario, ...]


@dataclass
class Model:
    domain: str
    bounded_contexts: list[BoundedContext] = field(default_factory=list)
    features: list[Feature] = field(default_factory=list)
    policies: list[Policy] = field(default_factory=list)
    boundaries: list[Boundary] = field(default_factory=list)
    process_managers: list[ProcessManager] = field(default_factory=list)
    external_systems: list[ExternalSystem] = field(default_factory=list)
    event_handlers: list[EventHandler] = field(default_factory=list)
    # 0010 wiring files: system name -> parsed YAML, per side
    outbound: dict[str, dict] = field(default_factory=dict)
    inbound: dict[str, dict] = field(default_factory=dict)

    def aggregates(self) -> list[Aggregate]:
        return [a for c in self.bounded_contexts for a in c.aggregates]

    def aggregate(self, context: str, name: str) -> Aggregate | None:
        for ctx in self.bounded_contexts:
            if ctx.name == context:
                return next((a for a in ctx.aggregates if a.name == name), None)
        return None

    def features_for(self, aggregate: Aggregate) -> list[Feature]:
        return [
            f for f in self.features
            if f.bounded_context == aggregate.bounded_context and f.aggregate == aggregate.name
        ]


# --- loading -----------------------------------------------------------------

_YAML_SUFFIXES = (".esdm.yaml", ".esdm.yml", ".yaml", ".yml")


def load_directory(path: str | Path) -> list[dict]:
    """Load every ESDM YAML doc under `path` (sorted, multi-doc aware)."""
    root = Path(path)
    documents: list[dict] = []
    files = sorted(p for p in root.rglob("*") if p.is_file() and _is_yaml(p.name))
    for file in files:
        for doc in yaml.load_all(file.read_text(), Loader=_EsdmYamlLoader):
            if isinstance(doc, dict) and doc:
                documents.append(doc)
    return documents


def _is_yaml(name: str) -> bool:
    return name.endswith(_YAML_SUFFIXES)


# --- factory -----------------------------------------------------------------


def create_model(documents: list[dict]) -> Model:
    by_kind: dict[str, list[dict]] = {}
    for doc in documents:
        by_kind.setdefault(str(doc.get("kind", "")), []).append(doc)

    domains = by_kind.get("domain", [])
    if not domains:
        raise ValueError("Model contains no domain document.")
    domain_name = str(domains[0].get("name"))

    contexts: dict[str, BoundedContext] = {}

    def context(name: str | None) -> BoundedContext:
        key = name or "default"
        if key not in contexts:
            contexts[key] = BoundedContext(name=key, domain=domain_name)
        return contexts[key]

    for doc in by_kind.get("bounded-context", []):
        context(str(doc.get("name")))

    aggregates: dict[str, Aggregate] = {}
    for doc in by_kind.get("aggregate", []):
        scope = _record(doc.get("scope"))
        ctx = context(scope.get("boundedContext"))
        identity_field = str(_record(doc.get("identifiedBy")).get("field", "id"))
        state = _schema_with_identity(Schema.from_raw(doc.get("state")), identity_field)
        aggregate = Aggregate(
            name=str(doc.get("name")),
            domain=domain_name,
            bounded_context=ctx.name,
            identity_field=identity_field,
            state=state,
        )
        ctx.aggregates.append(aggregate)
        aggregates[f"{ctx.name}/{aggregate.name}"] = aggregate

    # an event inherits the lifecycle of the command that publishes it
    event_lifecycle: dict[str, Lifecycle] = {}
    for doc in by_kind.get("command", []):
        life = Lifecycle.from_name(
            str(doc.get("name")), _annotation(doc, "esdm-extensions.io/lifecycle")
        )
        for event_name in _listy(doc.get("publishes")):
            event_lifecycle[str(event_name)] = life

    for doc in by_kind.get("event", []):
        scope = _record(doc.get("scope"))
        key = f"{scope.get('boundedContext') or 'default'}/{scope.get('aggregate')}"
        aggregate = aggregates.get(key)
        if aggregate is None:
            continue
        name = str(doc.get("name"))
        annotated = _annotation(doc, "esdm-extensions.io/lifecycle")
        life = Lifecycle(annotated) if annotated else event_lifecycle.get(name, Lifecycle.MUTATE)
        cloud_type = _annotation(doc, "cloudevents.type") or f"{domain_name}.{aggregate.name}.{name}"
        data = _schema_with_identity(Schema.from_raw(doc.get("data")), aggregate.identity_field)
        aggregate.events.append(
            Event(name, domain_name, aggregate.bounded_context, aggregate.name, data, life, str(cloud_type))
        )

    for doc in by_kind.get("command", []):
        scope = _record(doc.get("scope"))
        key = f"{scope.get('boundedContext') or 'default'}/{scope.get('aggregate')}"
        aggregate = aggregates.get(key)
        if aggregate is None:
            continue
        name = str(doc.get("name"))
        life = Lifecycle.from_name(name, _annotation(doc, "esdm-extensions.io/lifecycle"))
        data = _schema_with_identity(Schema.from_raw(doc.get("data")), aggregate.identity_field)
        aggregate.commands.append(
            Command(
                name, domain_name, aggregate.bounded_context, aggregate.name,
                data, tuple(str(e) for e in _listy(doc.get("publishes"))), life,
            )
        )

    for doc in by_kind.get("state-machine", []):
        scope = _record(doc.get("scope"))
        key = f"{scope.get('boundedContext') or 'default'}/{scope.get('aggregate')}"
        aggregate = aggregates.get(key)
        if aggregate is None:
            continue
        states = tuple(
            State(str(_record(s).get("name")), bool(_record(s).get("final", False)))
            for s in _listy(doc.get("states"))
        )
        transitions = tuple(
            Transition(str(_record(t).get("on")), str(_record(t).get("to")))
            for t in _listy(doc.get("transitions"))
        )
        admits = tuple(
            Admit(
                str(_record(a).get("command")),
                tuple(str(s) for s in _listy(_record(a).get("from"))),
                _record(a).get("when"),
            )
            for a in _listy(doc.get("admits"))
        )
        aggregate.state_machine = StateMachine(str(doc.get("initial")), states, transitions, admits)

    for doc in by_kind.get("read-model", []):
        scope = _record(doc.get("scope"))
        ctx = context(scope.get("boundedContext"))
        projections = [
            Projection(
                str(_record(p).get("aggregate")),
                str(_record(p).get("event")),
                _record(p).get("rule"),
            )
            for p in _listy(doc.get("projections"))
        ]
        ctx.read_models.append(
            ReadModel(
                name=str(doc.get("name")),
                domain=domain_name,
                bounded_context=ctx.name,
                paradigm=doc.get("paradigm"),
                columns=Schema.from_raw(doc.get("schema")),
                projections=projections,
                annotations=_annotations(doc),
            )
        )

    for doc in by_kind.get("query", []):
        scope = _record(doc.get("scope"))
        ctx = context(scope.get("boundedContext"))
        document_is_feel = is_feel_document(doc)
        constraints = tuple(
            Constraint(str(_record(c).get("name") or f"constraint-{i + 1}"), str(_record(c).get("rule") or ""))
            for i, c in enumerate(_listy(doc.get("constraints")))
        )
        rules_are_feel = document_is_feel or any(c.rule.strip().startswith("feel:") for c in constraints)
        ctx.queries.append(
            Query(
                name=str(doc.get("name")),
                domain=domain_name,
                bounded_context=ctx.name,
                read_model=str(doc.get("readModel")),
                parameters=Schema.from_raw(doc.get("parameters")),
                raw_parameters=_record(doc.get("parameters")),
                constraints=tuple(
                    Constraint(c.name, feel_source(c.rule, document_is_feel))
                    for c in constraints
                    if feel_source(c.rule, document_is_feel) is not None
                ),
                annotations=_annotations(doc),
                feel=rules_are_feel,
                result_is_list=_record(doc.get("result")).get("type", "array") == "array",
                paradigm=doc.get("paradigm"),
            )
        )

    features: list[Feature] = []
    for doc in by_kind.get("feature", []):
        scope = _record(doc.get("scope"))
        if not scope.get("aggregate"):
            continue
        features.append(_parse_feature(doc, domain_name, scope))

    policies: list[Policy] = []
    for doc in by_kind.get("policy", []):
        handle = _record(next(iter(_listy(doc.get("handles"))), None))
        emit = _record(next(iter(_listy(doc.get("emits"))), None))
        if not handle.get("aggregate") or not emit.get("aggregate"):
            continue  # only aggregate-bound handle/emit are supported for now
        policies.append(
            Policy(
                name=str(doc.get("name")),
                domain=domain_name,
                handle_context=str(handle.get("boundedContext") or "default"),
                handle_aggregate=str(handle.get("aggregate")),
                handle_event=str(handle.get("event") or ""),
                emit_context=str(emit.get("boundedContext") or "default"),
                emit_aggregate=str(emit.get("aggregate")),
                emit_command=str(emit.get("command") or ""),
                mapping=str(_annotation(doc, MAPPING_ANNOTATION) or ""),
            )
        )

    return Model(
        domain=domain_name,
        bounded_contexts=list(contexts.values()),
        features=features,
        policies=policies,
        boundaries=[_parse_boundary(d, domain_name) for d in by_kind.get("dynamic-consistency-boundary", [])],
        process_managers=[_parse_process_manager(d, domain_name) for d in by_kind.get("process-manager", [])],
        external_systems=[
            ExternalSystem(
                name=str(d.get("name")),
                direction=str(d.get("direction") or "outbound"),
                category=str(d.get("category") or ""),
                capabilities=tuple(str(c) for c in _listy(d.get("capabilities"))),
            )
            for d in by_kind.get("external-system", [])
        ],
        event_handlers=[
            EventHandler(
                name=str(d.get("name")),
                delivery=str(d.get("deliveryGuarantee") or "at-least-once"),
                handles=tuple(_event_ref(h) for h in _listy(d.get("handles"))),
                side_effects=tuple(
                    SideEffect(
                        type=str(_record(e).get("type") or ""),
                        external_system=_record(e).get("externalSystem"),
                        rule=str(_record(e).get("rule") or ""),
                    )
                    for e in _listy(d.get("sideEffects"))
                ),
            )
            for d in by_kind.get("event-handler", [])
        ],
    )


def _event_ref(raw: Any) -> EventRef:
    raw = _record(raw)
    return EventRef(
        str(raw.get("boundedContext") or "default"), str(raw.get("aggregate") or ""), str(raw.get("event") or "")
    )


def _parse_boundary(doc: dict, domain: str) -> Boundary:
    document_is_feel = is_feel_document(doc)
    consults = tuple(
        Consult(
            str(_record(c).get("boundedContext") or "default"),
            str(_record(c).get("aggregate") or ""),
            str(_record(c).get("event") or ""),
            feel_source(_record(c).get("criteria"), document_is_feel) or "",
        )
        for c in _listy(doc.get("consults"))
    )
    invariants = tuple(
        NamedRule(str(_record(i).get("name") or f"invariant-{n + 1}"), feel_source(_record(i).get("rule"), document_is_feel) or "")
        for n, i in enumerate(_listy(doc.get("invariants")))
    )
    raw_rules = [_record(c).get("criteria") for c in _listy(doc.get("consults"))] + [
        _record(i).get("rule") for i in _listy(doc.get("invariants"))
    ]
    feel = bool(raw_rules) and all(feel_source(r, document_is_feel) is not None for r in raw_rules)
    return Boundary(
        name=str(doc.get("name")),
        domain=domain,
        bounded_context=str(_record(doc.get("scope")).get("boundedContext") or "default"),
        keys=tuple(
            BoundaryKey(str(_record(k).get("name")), str(_record(k).get("source") or ""), _record(k).get("field"))
            for k in _listy(doc.get("identifiedBy"))
        ),
        consults=consults,
        invariants=invariants,
        feel=feel,
    )


def _parse_process_manager(doc: dict, domain: str) -> ProcessManager:
    document_is_feel = is_feel_document(doc)
    timers = []
    for raw in _listy(doc.get("timers")):
        raw = _record(raw)
        after = _record(raw.get("after"))
        timers.append(
            Timer(
                name=str(raw.get("name")),
                after_value=int(after["value"]) if "value" in after else None,
                after_unit=str(after.get("unit")) if after.get("unit") else None,
                at=str(raw["at"]) if raw.get("at") else None,
            )
        )
    reactions = []
    rules = []
    for raw in _listy(doc.get("reactions")):
        raw = _record(raw)
        when = _record(raw.get("when"))
        rules.append(raw.get("rule"))
        reactions.append(
            Reaction(
                event=_event_ref(when) if when.get("event") else None,
                timer=str(when["timer"]) if when.get("timer") else None,
                rule=feel_source(raw.get("rule"), document_is_feel) or str(raw.get("rule") or ""),
                set_timers=tuple(str(t) for t in _listy(raw.get("setTimers"))),
                cancel_timers=tuple(str(t) for t in _listy(raw.get("cancelTimers"))),
                emits=tuple(
                    CommandRef(
                        str(_record(e).get("boundedContext") or "default"),
                        str(_record(e).get("aggregate") or ""),
                        str(_record(e).get("command") or ""),
                    )
                    for e in _listy(raw.get("emits"))
                ),
            )
        )
    ends = []
    for n, raw in enumerate(_listy(doc.get("endsWhen"))):
        raw = _record(raw)
        rules.append(raw.get("condition"))
        ends.append(NamedRule(str(raw.get("name") or f"end-{n + 1}"), feel_source(raw.get("condition"), document_is_feel) or ""))
    feel = all(feel_source(r, document_is_feel) is not None for r in rules if r is not None)
    return ProcessManager(
        name=str(doc.get("name")),
        domain=domain,
        delivery=str(doc.get("deliveryGuarantee") or "at-least-once"),
        idempotency_owner=str(_record(doc.get("idempotency")).get("owner") or "self"),
        correlation_field=str(_record(doc.get("correlatedBy")).get("field") or "id"),
        state=Schema.from_raw(doc.get("state")),
        starts_when=tuple(_event_ref(e) for e in _listy(doc.get("startsWhen"))),
        ends_when=tuple(ends),
        timers=tuple(timers),
        reactions=tuple(reactions),
        feel=feel,
    )


def _parse_feature(doc: dict, domain: str, scope: dict) -> Feature:
    scenarios = []
    for raw in _listy(doc.get("scenarios")):
        raw = _record(raw)
        given = tuple(
            EventExample(str(_record(g).get("event")), _record(_record(g).get("data")))
            for g in _listy(raw.get("given"))
        )
        when = _record(raw.get("when"))
        then = _record(raw.get("then"))
        then_events = tuple(
            EventExample(str(_record(e).get("event")), _record(_record(e).get("data")))
            for e in _listy(then.get("events"))
        )
        rejection = _record(then.get("rejection")).get("reason") if "rejection" in then else None
        scenarios.append(
            Scenario(
                name=str(raw.get("name")),
                given=given,
                command_name=str(when.get("command")),
                command_data=_record(when.get("data")),
                then_events=then_events,
                rejection_reason=str(rejection) if rejection is not None else None,
            )
        )
    return Feature(
        name=str(doc.get("name")),
        domain=domain,
        bounded_context=str(scope.get("boundedContext") or "default"),
        aggregate=str(scope.get("aggregate")),
        scenarios=tuple(scenarios),
    )
