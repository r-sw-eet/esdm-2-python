"""The stack-neutral ESDM model: typed nodes, the YAML loader, and the factory.

`load_directory` reads a dir of multi-doc ESDM YAML into raw dicts; `create_model`
groups them by `kind` and wires the cross-references into a `Model`. Nothing here
knows about Django — that lives in the adapter. Mirrors the model layer of
`esdm-2-symfony/src/Model` and `esdm-2-nimbus/src/model`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterator, TypeVar

import yaml

from .lifecycle import Lifecycle


class ModelError(ValueError):
    """A model, a wiring file or a config that cannot be read at all."""


class _CoreLoader(yaml.SafeLoader):
    """YAML 1.2 with the core schema, as the sibling generators read it: `on`, `012` and `2026-01-01`
    are a text, a number and a text. PyYAML alone reads YAML 1.1."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if key == "<<" and key_node.style is None:
                raise yaml.YAMLError('a merge key "<<" is not YAML 1.2, write the keys out')
            if not isinstance(key, (str, int, float)) and key is not None:
                raise yaml.YAMLError("a key is no plain value")
            if key in seen:
                raise yaml.YAMLError(f'the key "{key}" stands twice in one mapping')
            seen.add(key)
        return super().construct_mapping(node, deep=deep)

    def construct_core_int(self, node: yaml.ScalarNode) -> int:
        text = str(self.construct_scalar(node))
        return int(text, 0) if text.startswith(("0o", "0x")) else int(text)


_CoreLoader.yaml_implicit_resolvers = {}
for _tag, _form, _first in (
    ("bool", r"true|True|TRUE|false|False|FALSE", "tTfF"),
    ("int", r"[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+", "-+0123456789"),
    ("float", r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)",
     "-+.0123456789"),
    ("null", r"~|null|Null|NULL|", ["~", "n", "N", ""]),
):
    _CoreLoader.add_implicit_resolver(f"tag:yaml.org,2002:{_tag}", re.compile(f"^(?:{_form})$"), list(_first))
_CoreLoader.add_constructor("tag:yaml.org,2002:int", _CoreLoader.construct_core_int)


def read_yaml(text: str, file: str) -> list[dict]:
    """The YAML documents of a file that hold something; everything else than a mapping names its file."""
    try:
        documents = list(yaml.load_all(text, Loader=_CoreLoader))
    except (yaml.YAMLError, ValueError) as error:
        raise ModelError(f"{file}: {' '.join(str(error).split())}") from error
    if any(document is not None and not isinstance(document, dict) for document in documents):
        raise ModelError(f"{file}: a document is not a YAML mapping")
    return [document for document in documents if document]


@dataclass
class Findings:
    """What the checks found, each as `<code>: <document>: <text>`."""

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def add(self, other: Findings) -> None:
        self.errors += other.errors
        self.warnings += other.warnings

# --- defensive coercion (odd YAML degrades instead of throwing) --------------


def _record(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _listy(value: Any) -> list:
    if isinstance(value, list):
        return value
    return [] if value is None else [value]


NAMESPACE = "esdm-extensions.io/"
MAPPING_ANNOTATION = NAMESPACE + "mapping"
LANG_ANNOTATION = NAMESPACE + "lang"
LIFECYCLE_ANNOTATION = NAMESPACE + "lifecycle"
ALLOWED_ANNOTATION = NAMESPACE + "allowed-while-broken"
_PREFIX = re.compile(r"\s*feel:\s+")


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _annotations(doc: dict) -> dict[str, str]:
    found = _record(_record(doc.get("metadata")).get("annotations"))
    return {str(name): _text(value) for name, value in found.items() if value is not None}


def _annotation(doc: dict, name: str) -> str | None:
    return _annotations(doc).get(name)


def _has_prefix(rule: Any) -> bool:
    """0002: the prefix `feel: ` marks one rule of a document that is not declared as FEEL."""
    return _PREFIX.match(_text(rule)) is not None


def _without_prefix(rule: Any) -> str:
    return _PREFIX.sub("", _text(rule), count=1) if _has_prefix(rule) else _text(rule)


# --- schema ------------------------------------------------------------------


T = TypeVar("T")


def known(found: T | None) -> T:
    """What a name points at once the gates have checked that it is declared."""
    if found is None:
        raise ValueError("a name of the model points at nothing")
    return found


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
    # The JSON Schema as the model has it: the checks read words that no code is emitted for.
    schema: dict = field(default_factory=dict)

    def with_identity(self, is_identity: bool) -> "Field":
        return replace(self, is_identity=is_identity)

    def property_named(self, property_name: str) -> "Field | None":
        """The field reached by `a.b`, or None when this field has no such property."""
        return next((f for f in self.nested if f.name == property_name), None)

    @property
    def is_collection(self) -> bool:
        return self.json_type == "array"


@dataclass(frozen=True)
class Schema:
    fields: tuple[Field, ...] = ()
    raw: dict = field(default_factory=dict)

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
        return Schema(tuple(fields), raw)


def _json_type(stated: Any) -> str:
    """The one type a schema declares; with several of them, or none, the value is open."""
    return stated if isinstance(stated, str) else "mixed"


def _build_field(name: str, spec: Any, required: bool) -> Field:
    """Keeps an object's own properties and an array's element, which FEEL needs to bind against."""
    spec = _record(spec)
    json_type = _json_type(spec.get("type"))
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
        schema=spec,
    )


def _schema_with_identity(schema: Schema, identity_field: str) -> Schema:
    return Schema(tuple(f.with_identity(f.name == identity_field) for f in schema), schema.raw)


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
    neutral: tuple[str, ...] = ()
    name: str = ""

    def transition_target(self, event: str) -> str | None:
        return next((t.to for t in self.transitions if t.event == event), None)

    def admit_for(self, command: str) -> Admit | None:
        return next((a for a in self.admits if a.command == command), None)

    def state(self, name: str) -> State | None:
        return next((s for s in self.states if s.name == name), None)

    def admitted_in(self, command: str) -> tuple[str, ...]:
        """The states a command is taken in: those of its entry, else every state that is not final."""
        admit = self.admit_for(command)
        if admit is not None and admit.from_states:
            return admit.from_states
        return tuple(s.name for s in self.states if not s.final)


@dataclass(frozen=True)
class NamedRule:
    """A named rule of a document; one that is not FEEL is prose and is not compiled."""

    name: str
    rule: str
    feel: bool = True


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
    # The boundary a command without an aggregate is bound to (0007 section 8)
    boundary: str | None = None
    # The invariants that do not stop this command while they are broken already (0002)
    allowed_while_broken: tuple[str, ...] = ()

    @property
    def is_create(self) -> bool:
        return self.lifecycle is Lifecycle.CREATE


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
    invariants: tuple[NamedRule, ...] = ()
    # The unit of a context that holds its free-standing events and the commands bound to its boundaries
    free: bool = False

    def non_identity_state(self) -> list[Field]:
        return [f for f in self.state if not f.is_identity]

    def event(self, name: str) -> Event | None:
        return next((e for e in self.events if e.name == name), None)

    def command(self, name: str) -> Command | None:
        return next((c for c in self.commands if c.name == name), None)

    def inputs(self, command: "Command") -> list[Field]:
        """The fields a caller sends: a mutate names its aggregate also where the model leaves the id out."""
        if command.is_create or command.data.has(self.identity_field):
            return list(command.data)
        return [Field(self.identity_field, "string", True, None, False, True), *command.data]


@dataclass
class Projection:
    bounded_context: str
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


@dataclass
class Query:
    name: str
    domain: str
    bounded_context: str
    read_model: str
    parameters: Schema
    # 0008: the raw JSON Schema of `parameters` (enum, minimum, maximum, maxLength live here)
    raw_parameters: dict = field(default_factory=dict)
    constraints: tuple[NamedRule, ...] = ()
    annotations: dict[str, str] = field(default_factory=dict)
    result: dict = field(default_factory=dict)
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
class BoundaryKey:
    name: str
    source: str
    field: str | None
    value: str | None = None
    generator: str | None = None


@dataclass(frozen=True)
class Consult:
    bounded_context: str
    aggregate: str
    event: str
    criteria: str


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
    boundary: str | None = None


@dataclass(frozen=True)
class Policy:
    """A stateless reaction (0005): every handled event sends every command, in the order of `emits`."""

    name: str
    domain: str
    handles: tuple[EventRef, ...]
    emits: tuple[CommandRef, ...]
    mapping: str = ""
    constraints: tuple[NamedRule, ...] = ()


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
    correlation_source: str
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
    external_system: str
    rule: str


@dataclass(frozen=True)
class EventHandler:
    name: str
    delivery: str
    handles: tuple[EventRef, ...]
    side_effects: tuple[SideEffect, ...]
    constraints: tuple[NamedRule, ...] = ()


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
    # What the loader found: references that lead nowhere, documents and annotations that mean nothing
    findings: Findings = field(default_factory=Findings)

    def aggregates(self) -> list[Aggregate]:
        return [a for c in self.bounded_contexts for a in c.aggregates]

    def aggregate(self, context: str, name: str) -> Aggregate | None:
        for ctx in self.bounded_contexts:
            if ctx.name == context:
                return next((a for a in ctx.aggregates if a.name == name), None)
        return None

    def event(self, ref: EventRef | Projection | Consult) -> Event | None:
        aggregate = self.aggregate(ref.bounded_context, ref.aggregate)
        return None if aggregate is None else aggregate.event(ref.event)

    def command(self, ref: CommandRef) -> tuple[Aggregate, Command] | None:
        aggregate = self.aggregate(ref.bounded_context, ref.aggregate)
        found = None if aggregate is None else aggregate.command(ref.command)
        if aggregate is None or found is None or ref.boundary != found.boundary:
            return None
        return aggregate, found

    def features_for(self, aggregate: Aggregate) -> list[Feature]:
        return [
            f for f in self.features
            if f.bounded_context == aggregate.bounded_context and f.aggregate == aggregate.name
        ]


# --- loading -----------------------------------------------------------------


def load_directory(path: str | Path) -> list[dict]:
    """Load every ESDM YAML doc under `path` (sorted, multi-doc aware)."""
    root = Path(path)
    if not root.is_dir():
        raise ModelError(f'the model directory "{path}" does not exist')
    files = sorted(p for p in root.rglob("*") if p.is_file() and p.name.endswith((".yaml", ".yml")))
    return [document for file in files for document in read_yaml(_read(file), str(file.relative_to(root)))]


def _read(file: Path) -> str:
    try:
        return file.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ModelError(f"{file.name}: the file is not UTF-8") from None


# --- factory -----------------------------------------------------------------

# Kinds that carry no behaviour a generated app could have.
_DESCRIPTIVE = {"subdomain", "context-mapping", "entity", "value-object", "domain-service", "actor", "story"}
_COMPILED = {"domain", "bounded-context", "aggregate", "event", "command", "state-machine", "read-model", "query", "feature",
             "policy", "dynamic-consistency-boundary", "process-manager", "external-system", "event-handler"}
# Rules that no generator compiles (0002), by kind.
_NOT_COMPILED = {
    "command": ("constraints",),
    "value-object": ("invariants", "constraints"),
    "entity": ("invariants", "constraints"),
    "domain-service": ("rules",),
    "process-manager": ("invariants", "constraints"),
}
# Where an annotation of the namespace is read; an empty set is every kind. A misplaced mapping is an error of 0005.
_ANNOTATIONS: dict[str, set[str]] = {
    "lang": set(),
    "mapping": set(),
    "lifecycle": {"command", "event"},
    "allowed-while-broken": {"command"},
    "facets": {"query"},
    **{name: {"read-model"} for name in ("search-fields", "geo-point", "search-prefix", "search-typos",
                                         "search-second-spelling", "search-synonyms", "search-stemming", "search-prefixes")},
}
_MACHINE_KEYS = {
    "document": ("apiVersion", "kind", "name", "description", "metadata", "scope", "initial", "states", "transitions",
                 "admits", "neutral"),
    "scope": ("domain", "boundedContext", "aggregate"),
    "states": ("name", "final", "description"),
    "transitions": ("on", "to", "description"),
    "admits": ("command", "from", "when", "description"),
}


def create_model(documents: list[dict], options: dict | None = None) -> Model:
    """The documents as a resolved model; what leads nowhere or means nothing is in its `findings`."""
    return _Factory(documents, options or {}).build()


class _Factory:
    def __init__(self, documents: list[dict], options: dict) -> None:
        self.findings = Findings()
        self.options = options
        self.lang = _record(options.get("rules")).get("lang")
        self.contexts: dict[str, BoundedContext] = {}
        self.units: dict[tuple[str, str], Aggregate] = {}
        self.by_kind: dict[str, list[dict]] = {}
        if self.lang is not None and self.lang != "feel":
            self.error("0002 E5", f'options.rules.lang: "{self.lang}" is not a known language, only "feel" is')
        seen: set[str] = set()
        for document in documents:
            self._sort_in(document, seen)
        self.domain = self._domain()

    def error(self, code: str, message: str) -> None:
        self.findings.errors.append(f"{code}: {message}")

    def warning(self, code: str, message: str) -> None:
        self.findings.warnings.append(f"{code}: {message}")

    def _declared(self, document: dict) -> bool:
        """Whether the whole document is FEEL: by the config of the project or by its annotation."""
        return self.lang == "feel" or _annotation(document, LANG_ANNOTATION) == "feel"

    def _rules(self, document: dict, key: str, name: str = "rule") -> tuple[NamedRule, ...]:
        declared = self._declared(document)
        return tuple(NamedRule(_text(_record(raw).get("name")), _without_prefix(_record(raw).get(name)),
                               declared or _has_prefix(_record(raw).get(name)))
                     for raw in _listy(document.get(key)))

    def _sort_in(self, document: dict, seen: set[str]) -> None:
        kind, scope = _text(document.get("kind")), _record(document.get("scope"))
        at = f'{kind} "{document.get("name")}"'
        identity = repr([kind, scope.get("boundedContext"), scope.get("aggregate"), document.get("name")])
        if identity in seen and kind not in ("", "domain"):  # two domains have an error of their own
            self.error("core", f"{at}: the model has this document twice")
            return
        seen.add(identity)
        self.by_kind.setdefault(kind, []).append(document)
        lang = _annotation(document, LANG_ANNOTATION)
        if lang is not None and lang != "feel":
            self.error("0002 E5", f'{at}: "{lang}" is not a known language, only "feel" is')
        for name in _annotations(document):
            known = _ANNOTATIONS.get(name.removeprefix(NAMESPACE))
            if name.startswith(NAMESPACE) and (known is None or known and kind not in known):
                self.warning("0002 W3", f'{at}: the annotation "{name}" means nothing here')
        if kind not in _COMPILED and "/state-machine/" in _text(document.get("apiVersion")):
            self.error("0001 E10", f"{at}: the kind is not state-machine")
        elif kind not in _COMPILED | _DESCRIPTIVE:
            self.warning("0002 W2", f"{at}: the kind is not known, the document is not compiled")
        for key in _NOT_COMPILED.get(kind, ()):
            for rule in self._rules(document, key):
                if rule.feel:
                    self.warning("0002 W2", f'{at}: {key} "{rule.name}" is FEEL and is not compiled')

    def _domain(self) -> str:
        domains = self.by_kind.get("domain", [])
        if not domains:
            raise ModelError("the model has no domain document")
        if len(domains) > 1:
            names = ", ".join(_text(d.get("name")) for d in domains)
            raise ModelError(f"the model has {len(domains)} domains ({names}), an app has one")
        return _text(domains[0].get("name"))

    def _context(self, name: str) -> BoundedContext:
        return self.contexts.setdefault(name, BoundedContext(name=name, domain=self.domain))

    def _context_of(self, document: dict) -> BoundedContext:
        return self._context(_text(_record(document.get("scope")).get("boundedContext") or "default"))

    def _meets(self, what: str, name: str, own: str, others: list[str]) -> None:
        """Rows and refusals name no context, so a name stands for one thing in the whole model."""
        for other in [c for c in others if c != own][:1]:
            self.error("core", f'{what} "{name}": the contexts "{other}" and "{own}" both have it')

    def build(self) -> Model:
        for document in self.by_kind.get("bounded-context", []):
            self._context(_text(document.get("name")))
        self._aggregates()
        self._events()
        self._commands()
        for document in self.by_kind.get("state-machine", []):
            self._state_machine(document)
        self._read_models()
        self._queries()
        policies = self._policies()
        for document in self.by_kind.get("feature", []):
            if "aggregate" not in _record(document.get("scope")):
                self.warning("core", f'feature "{document.get("name")}": only a feature of an aggregate becomes a test, '
                                     "the document is not compiled")
        return Model(
            domain=self.domain,
            bounded_contexts=list(self.contexts.values()),
            features=[_parse_feature(d, self.domain) for d in self.by_kind.get("feature", [])
                      if "aggregate" in _record(d.get("scope"))],
            policies=policies,
            boundaries=self._boundaries(),
            process_managers=[self._process_manager(d) for d in self.by_kind.get("process-manager", [])],
            external_systems=[
                ExternalSystem(_text(d.get("name")), _text(d.get("direction")), _text(d.get("category")),
                               tuple(_text(c) for c in _listy(d.get("capabilities"))))
                for d in self.by_kind.get("external-system", [])],
            event_handlers=[
                EventHandler(
                    name=_text(d.get("name")),
                    delivery=_text(d.get("deliveryGuarantee")),
                    handles=tuple(self._event_ref(h) for h in _listy(d.get("handles"))),
                    side_effects=tuple(
                        SideEffect(_text(e.get("type")), _text(e.get("externalSystem")), _text(e.get("rule")))
                        for e in map(_record, _listy(d.get("sideEffects")))),
                    constraints=self._rules(d, "constraints"))
                for d in self.by_kind.get("event-handler", [])],
            findings=self.findings,
        )

    # --- aggregates, events, commands ---

    def _aggregates(self) -> None:
        rejected = {(_record(feature.get("scope")).get("aggregate"), _rejection(_record(scenario.get("then"))))
                    for feature in self.by_kind.get("feature", []) for scenario in map(_record, _listy(feature.get("scenarios")))}
        for document in self.by_kind.get("aggregate", []):
            context, name = self._context_of(document), _text(document.get("name"))
            identity = _text(_record(document.get("identifiedBy")).get("field") or "id")
            namesake = next((a for a in self.units.values() if a.name == name), None)
            if namesake is not None:
                self.error("core", f'aggregate "{name}": the contexts "{namesake.bounded_context}" and "{context.name}" both '
                                   "have it, and event types and subjects name no context, so the streams would meet")
            aggregate = Aggregate(
                name=name, domain=self.domain, bounded_context=context.name, identity_field=identity,
                state=_schema_with_identity(Schema.from_raw(document.get("state")), identity),
                # One in prose that a scenario proves is enforced elsewhere, such as by the state machine.
                invariants=tuple(rule for rule in self._rules(document, "invariants")
                                 if rule.feel or (name, rule.name) not in rejected))
            context.aggregates.append(aggregate)
            self.units[context.name, name] = aggregate

    def _free(self, context: str, at: str) -> Aggregate | None:
        """The free-standing events of a context and the commands bound to its boundaries live in one unit of its name."""
        namesake = next((a for a in self.units.values() if not a.free and a.name == context), None)
        if namesake is not None:
            self.error("0007 E10", f'{at}: the context "{context}" has the name of an aggregate of '
                                   f'"{namesake.bounded_context}", so the streams would meet')
            return None
        if (context, context) not in self.units:
            unit = Aggregate(name=context, domain=self.domain, bounded_context=context, identity_field="id", state=Schema(),
                             free=True)
            self._context(context).aggregates.append(unit)
            self.units[context, context] = unit
        return self.units[context, context]

    def _unit_of(self, document: dict, bound: bool) -> Aggregate | None:
        scope, at = _record(document.get("scope")), f'{document.get("kind")} "{document.get("name")}"'
        context, name = _text(scope.get("boundedContext") or "default"), scope.get("aggregate")
        if name is None:
            if not bound or scope.get("dynamicConsistencyBoundary") is not None:
                return self._free(context, at)
            self.error("0007 E7", f"{at}: the scope names neither an aggregate nor a boundary")
            return None
        found = self.units.get((context, _text(name)))
        if found is None or found.free:
            self.error("core", f'{at}: the aggregate "{name}" does not exist in "{context}"')
            return None
        return found

    def _lifecycle(self, document: dict, name: str, annotation: str | None) -> Lifecycle:
        try:
            return Lifecycle.from_name(name, annotation)
        except ValueError as error:
            self.error("core", f'{document.get("kind")} "{name}": {error}')
            return Lifecycle.MUTATE

    def _publishers(self) -> dict[tuple, list[tuple[str, Lifecycle]]]:
        """Who publishes an event and as what: of several events the first creates and the last deletes."""
        out: dict[tuple, list[tuple[str, Lifecycle]]] = {}
        for document in self.by_kind.get("command", []):
            scope, name = _record(document.get("scope")), _text(document.get("name"))
            annotation = _annotation(document, LIFECYCLE_ANNOTATION)
            try:
                lifecycle = Lifecycle.from_name(name, annotation)
            except ValueError:
                continue  # the command itself has the error
            events = _listy(document.get("publishes"))
            for index, event in enumerate(events):
                own = Lifecycle.MUTATE if lifecycle is Lifecycle.CREATE and index > 0 \
                    or lifecycle is Lifecycle.DELETE and index < len(events) - 1 else lifecycle
                key = (_text(scope.get("boundedContext") or "default"), _text(scope.get("aggregate")), _text(event))
                out.setdefault(key, []).append((name, own))
        return out

    def _events(self) -> None:
        publishers = self._publishers()
        typed: dict[str, Event] = {}
        for document in self.by_kind.get("event", []):
            unit = self._unit_of(document, False)
            if unit is None:
                continue
            name, annotated = _text(document.get("name")), _annotation(document, LIFECYCLE_ANNOTATION)
            published = publishers.get((unit.bounded_context, unit.name, name), [])
            if annotated is not None:
                lifecycle = self._lifecycle(document, name, annotated)
            elif unit.free:
                lifecycle = Lifecycle.CREATE
            else:
                lifecycle = published[0][1] if published else Lifecycle.MUTATE
                for command, other in [p for p in published if p[1] is not lifecycle][:1]:
                    self.error("core", f'event "{name}": "{published[0][0]}" publishes it as {lifecycle.value}, "{command}" as '
                                       f'{other.value}; the annotation "{LIFECYCLE_ANNOTATION}" on the event decides')
            data = Schema.from_raw(document.get("data"))
            event = Event(name, self.domain, unit.bounded_context, unit.name,
                          data if unit.free else _schema_with_identity(data, unit.identity_field), lifecycle,
                          _annotation(document, "cloudevents.type") or f"{self.domain}.{unit.name}.{name}")
            unit.events.append(event)
            other_event = typed.setdefault(event.type, event)
            # The same event of an aggregate that stands in two contexts has the error of the aggregate.
            if (other_event.aggregate, other_event.name) != (event.aggregate, event.name):
                self.error("core", f'event "{name}": "{other_event.name}" has the type "{event.type}" too')

    def _commands(self) -> None:
        for document in self.by_kind.get("command", []):
            unit = self._unit_of(document, True)
            if unit is None:
                continue
            name, at = _text(document.get("name")), f'command "{document.get("name")}"'
            publishes = tuple(_text(e) for e in _listy(document.get("publishes")))
            for event in [e for e in publishes if unit.event(e) is None]:
                if unit.free:
                    self.error("0007 E7", f'{at}: "{event}" is not a free-standing event of "{unit.name}"')
                else:
                    self.error("core", f'{at}: "{event}" is not an event of the aggregate "{unit.name}"')
            if not publishes:
                self.error("core", f"{at}: it publishes no event, so it would do nothing")
            lifecycle = Lifecycle.CREATE if unit.free \
                else self._lifecycle(document, name, _annotation(document, LIFECYCLE_ANNOTATION))
            data = Schema.from_raw(document.get("data"))
            if lifecycle is not Lifecycle.CREATE and not data.has(unit.identity_field):
                self.error("core", f'{at}: its lifecycle is {lifecycle.value} and it has no "{unit.identity_field}", '
                                   f"so it names no {unit.name}")
            if any(a.bounded_context == unit.bounded_context and a.command(name) for a in self.units.values()):
                self.error("core", f'{at}: "{unit.bounded_context}" has a second command of this name')
            allowed = _annotation(document, ALLOWED_ANNOTATION)
            unit.commands.append(Command(
                name, self.domain, unit.bounded_context, unit.name,
                data if unit.free else _schema_with_identity(data, unit.identity_field), publishes, lifecycle,
                boundary=_text(_record(document.get("scope")).get("dynamicConsistencyBoundary")) if unit.free else None,
                allowed_while_broken=() if allowed is None else tuple(part.strip() for part in allowed.split(","))))

    def _state_machine(self, document: dict) -> None:
        """0001: what cannot be attached is an error, never a skipped document."""
        name, scope = _text(document.get("name")), _record(document.get("scope"))

        def fail(code: str, message: str) -> None:
            self.error(f"0001 {code}", f'state machine "{name}": {message}')

        def unknown(where: str, raw: Any, part: str) -> None:
            for key in _record(raw):
                if key not in _MACHINE_KEYS[part]:
                    fail("E10", f'{where} has the unknown key "{key}"')

        unknown("the document", document, "document")
        unknown("scope", scope, "scope")
        parts = {part: [_record(raw) for raw in _listy(document.get(part))] for part in ("states", "transitions", "admits")}
        for part, entries in parts.items():
            for index, raw in enumerate(entries):
                unknown(f"{part}[{index}]", raw, part)
        for index, admit in enumerate(parts["admits"]):
            if not _listy(admit.get("from")):
                fail("E7", f'admits[{index}] "{admit.get("command")}" has no "from"')
        context, of = _text(scope.get("boundedContext") or "default"), _text(scope.get("aggregate"))
        aggregate = self.units.get((context, of))
        if aggregate is None or aggregate.free:
            fail("E1", f'the aggregate "{of}" does not exist in the context "{context}"')
            return
        if aggregate.state_machine is not None:
            fail("E9", f'the aggregate "{of}" has the state machine "{aggregate.state_machine.name}" already')
            return
        aggregate.state_machine = StateMachine(
            initial=_text(document.get("initial")),
            states=tuple(State(_text(s.get("name")), s.get("final") is True) for s in parts["states"]),
            transitions=tuple(Transition(_text(t.get("on")), _text(t.get("to"))) for t in parts["transitions"]),
            admits=tuple(Admit(_text(a.get("command")), tuple(_text(s) for s in _listy(a.get("from"))),
                               None if a.get("when") is None else _without_prefix(a["when"])) for a in parts["admits"]),
            neutral=tuple(_text(e) for e in _listy(document.get("neutral"))),
            name=name)

    # --- read side ---

    def _read_models(self) -> None:
        for document in self.by_kind.get("read-model", []):
            context, name = self._context_of(document), _text(document.get("name"))
            projections = []
            for raw in map(_record, _listy(document.get("projections"))):
                producer = _text(raw.get("boundedContext") or context.name)
                projections.append(Projection(producer, _text(raw.get("aggregate") or producer), _text(raw.get("event")),
                                              raw.get("rule")))
            self._meets("read model", name, context.name, [c.name for c in self.contexts.values() if c.read_model(name)])
            context.read_models.append(ReadModel(
                name=name, domain=self.domain, bounded_context=context.name, paradigm=document.get("paradigm"),
                columns=Schema.from_raw(document.get("schema")), projections=projections, annotations=_annotations(document)))

    def _queries(self) -> None:
        for document in self.by_kind.get("query", []):
            context, result = self._context_of(document), _record(document.get("result"))
            context.queries.append(Query(
                name=_text(document.get("name")), domain=self.domain, bounded_context=context.name,
                read_model=_text(document.get("readModel")), parameters=Schema.from_raw(document.get("parameters")),
                raw_parameters=_record(document.get("parameters")), constraints=self._rules(document, "constraints"),
                annotations=_annotations(document), result=result, result_is_list=result.get("type") == "array",
                paradigm=document.get("paradigm")))

    # --- reactions ---

    def _unit_name(self, raw: dict) -> str:
        """Where a reference without an aggregate leads: the free unit of the context, if it has one."""
        context = _text(raw.get("boundedContext") or "default")
        unit = self.units.get((context, context))
        return _text(raw.get("aggregate") or (context if unit is not None and unit.free else ""))

    def _event_ref(self, raw: Any) -> EventRef:
        ref = _record(raw)
        return EventRef(_text(ref.get("boundedContext") or "default"), self._unit_name(ref), _text(ref.get("event")))

    def command_ref(self, raw: Any) -> CommandRef:
        ref = _record(raw)
        boundary = ref.get("dynamicConsistencyBoundary")
        return CommandRef(_text(ref.get("boundedContext") or "default"), self._unit_name(ref), _text(ref.get("command")),
                          None if boundary is None else _text(boundary))

    def _policies(self) -> list[Policy]:
        documents, mappings = self.by_kind.get("policy", []), _record(self.options.get("reactions"))
        names = {_text(d.get("name")) for d in documents}
        for name, mapping in mappings.items():
            if name not in names:
                self.error("0005 E7", f'options.reactions: "{name}" is not a policy of the model')
            elif not isinstance(mapping, str):
                self.error("0005 E4", f'policy "{name}": the mapping in options.reactions is not a text')
        for kind, others in self.by_kind.items():
            for document in others if kind != "policy" else ():
                if _annotation(document, MAPPING_ANNOTATION) is not None:
                    self.error("0005 E6", f'{kind} "{document.get("name")}": a mapping belongs to a policy only')
        out = []
        for document in documents:
            name = _text(document.get("name"))
            configured = mappings.get(name)
            out.append(Policy(
                name=name, domain=self.domain,
                handles=tuple(self._event_ref(h) for h in _listy(document.get("handles"))),
                emits=tuple(self.command_ref(e) for e in _listy(document.get("emits"))),
                mapping=configured if isinstance(configured, str) else _annotation(document, MAPPING_ANNOTATION) or "",
                constraints=self._rules(document, "constraints")))
        return out

    def _is_compiled(self, document: dict, *strings: tuple[str, str]) -> bool:
        """Process managers and boundaries are compiled as a whole: half a rule set is none."""
        if self._declared(document):
            return True
        marked = [_has_prefix(_record(raw).get(name)) for key, name in strings for raw in _listy(document.get(key))]
        if True in marked and False in marked:
            self.error("0002 E6", f'{document.get("kind")} "{document.get("name")}": some rules have the prefix "feel: " '
                                  "and some have not")
        return True in marked

    def _boundaries(self) -> list[Boundary]:
        out: list[Boundary] = []
        for document in self.by_kind.get("dynamic-consistency-boundary", []):
            name, context = _text(document.get("name")), _text(_record(document.get("scope")).get("boundedContext") or "default")
            self._meets("boundary", name, context, [b.bounded_context for b in out if b.name == name])
            consults = []
            for raw in _listy(document.get("consults")):
                ref = self._event_ref(raw)
                consults.append(Consult(ref.bounded_context, ref.aggregate, ref.event,
                                        _without_prefix(_record(raw).get("criteria"))))
            keys = [_record(raw) for raw in _listy(document.get("identifiedBy"))]
            out.append(Boundary(
                name=name, domain=self.domain, bounded_context=context,
                keys=tuple(BoundaryKey(_text(k.get("name")), _text(k.get("source")),
                                       *(None if k.get(part) is None else _text(k[part]) for part in ("field", "value", "generator")))
                           for k in keys),
                consults=tuple(consults), invariants=self._rules(document, "invariants"),
                feel=self._is_compiled(document, ("consults", "criteria"), ("invariants", "rule"))))
        return out

    def _process_manager(self, document: dict) -> ProcessManager:
        timers = []
        for raw in map(_record, _listy(document.get("timers"))):
            after = _record(raw.get("after"))
            timers.append(Timer(
                name=_text(raw.get("name")),
                after_value=after.get("value") if raw.get("after") is not None else None,
                after_unit=_text(after.get("unit")) if raw.get("after") is not None else None,
                at=None if raw.get("at") is None else _text(raw["at"])))
        reactions = []
        for raw in map(_record, _listy(document.get("reactions"))):
            when = _record(raw.get("when"))
            reactions.append(Reaction(
                event=self._event_ref(when) if "event" in when else None,
                timer=None if when.get("timer") is None else _text(when["timer"]),
                rule=_without_prefix(raw.get("rule")),
                set_timers=tuple(_text(t) for t in _listy(raw.get("setTimers"))),
                cancel_timers=tuple(_text(t) for t in _listy(raw.get("cancelTimers"))),
                emits=tuple(self.command_ref(e) for e in _listy(raw.get("emits")))))
        correlated = _record(document.get("correlatedBy"))
        return ProcessManager(
            name=_text(document.get("name")), domain=self.domain, delivery=_text(document.get("deliveryGuarantee")),
            idempotency_owner=_text(_record(document.get("idempotency")).get("owner")),
            correlation_source=_text(correlated.get("source")), correlation_field=_text(correlated.get("field")),
            state=Schema.from_raw(document.get("state")),
            starts_when=tuple(self._event_ref(e) for e in _listy(document.get("startsWhen"))),
            ends_when=self._rules(document, "endsWhen", "condition"), timers=tuple(timers), reactions=tuple(reactions),
            feel=self._is_compiled(document, ("reactions", "rule"), ("endsWhen", "condition")))


def _examples(raw: Any) -> tuple[EventExample, ...]:
    return tuple(EventExample(_text(e.get("event")), _record(e.get("data"))) for e in map(_record, _listy(raw)))


def _rejection(then: dict) -> str | None:
    """The invariant a rejection names (ESDM 0.15), or the reason of an older model; None without a rejection."""
    if "rejection" not in then:
        return None
    raw = _record(then.get("rejection"))
    return _text(raw.get("invariant") or raw.get("reason") or "rejected")


def _parse_feature(document: dict, domain: str) -> Feature:
    scope, scenarios = _record(document.get("scope")), []
    for raw in map(_record, _listy(document.get("scenarios"))):
        when, then = _record(raw.get("when")), _record(raw.get("then"))
        scenarios.append(Scenario(
            name=_text(raw.get("name")), given=_examples(raw.get("given")), command_name=_text(when.get("command")),
            command_data=_record(when.get("data")), then_events=_examples(then.get("events")), rejection_reason=_rejection(then)))
    return Feature(_text(document.get("name")), domain, _text(scope.get("boundedContext") or "default"),
                   _text(scope.get("aggregate")), tuple(scenarios))
