"""Proposal 0006: process managers, generator side.

Validates each FEEL process manager and renders `process_managers.py`, the definitions the emitted
engine runs (`shared/process_manager.py` and `shared/process_engine.py`, verbatim copies of `runtime/`).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path

from .feel import FeelError, Scope, Type, check, compile_mapping, compile_predicate, compile_to_python, parse, scope_of
from .lifecycle import Lifecycle
from .model import Aggregate, Command, Event, EventRef, Findings, Model, ProcessManager, Reaction
from .queries import _literal

_RUNTIME = Path(__file__).resolve().parent / "runtime"
CORE_SOURCE = (_RUNTIME / "process_manager.py").read_text()
ENGINE_SOURCE = (_RUNTIME / "process_engine.py").read_text()
_UNITS = ("seconds", "minutes", "hours", "days", "weeks", "months", "years")


@dataclass
class ReactionPlan:
    """A reaction with its rule, checked."""

    event: Event | None
    reaction: Reaction
    condition: dict | None = None
    set: dict[str, dict] = field(default_factory=dict)
    emits: list[tuple[Aggregate, Command, dict]] = field(default_factory=list)


@dataclass
class ProcessPlan:
    pm: ProcessManager
    starts: list[Event] = field(default_factory=list)
    feed: list[Event] = field(default_factory=list)
    reactions: list[ReactionPlan] = field(default_factory=list)
    ends: list[dict] = field(default_factory=list)


def _context(node: dict, what: str) -> dict[str, dict]:
    if node["t"] != "ctx":
        raise FeelError(f"{what} is not a FEEL context literal")
    return dict(node["entries"])


def _is_emit(node: dict) -> bool:
    """A payload, `null` for no command, or `if` over both, at any depth (0006 section 1)."""
    return node["t"] in ("ctx", "null") or node["t"] == "cond" and _is_emit(node["a"]) and _is_emit(node["b"])


def _admitted_again(aggregate: Aggregate, command: Command) -> bool:
    """Whether the state a command leaves its aggregate in admits the same command once more."""
    machine = aggregate.state_machine
    if machine is None:
        return True
    allowed = machine.admitted_in(command.name)
    states = allowed
    for event in command.publishes:
        target = machine.transition_target(event)
        states = states if target is None else (target,)
    return any(state in allowed for state in states)


class _Planner:
    def __init__(self, pm: ProcessManager, model: Model) -> None:
        self.pm, self.model = pm, model
        self.found = Findings()
        self.plan = ProcessPlan(pm)
        self.state = scope_of(pm.state)
        self.read: list[tuple[dict, str, Event | None]] = []

    def error(self, code: str, message: str) -> None:
        self.found.errors.append(f'0006 {code}: process manager "{self.pm.name}": {message}')

    def warning(self, code: str, message: str) -> None:
        self.found.warnings.append(f'0006 {code}: process manager "{self.pm.name}": {message}')

    def event(self, ref: EventRef) -> Event | None:
        event = self.model.event(ref)
        if event is None:
            self.error("E1", f'event "{ref.event}" does not exist')
            return None
        correlated = event.data.field(self.pm.correlation_field)
        if correlated is None:
            self.error("E1", f'"{self.pm.correlation_field}" is not a data property of "{event.name}"')
        elif not correlated.required:
            self.error("E1", f'"{self.pm.correlation_field}" is not required in "{event.name}"')
        if event not in self.plan.feed:
            self.plan.feed.append(event)
        return event

    def scope(self, event: Event | None, without: str | None = None) -> Scope:
        """The names of a rule: the state, and the event where one triggers it."""
        state = {name: type_ for name, type_ in self.state.items() if name != without}
        return {"state": Type("object", of=state), **({} if event is None else {"event": Type("object", of=scope_of(event.data))})}

    def bind(self, node: dict, where: str, event: Event | None, code: str, wanted: Type | str) -> None:
        self.read.append((node, where, event))
        for message in check(node, self.scope(event), wanted):
            # A name that is not there has its own code; what a rule gives belongs to the rule.
            own = "E7" if code == "E5" and message.startswith("unknown field") else code
            self.error(own, f"{where}: {message}")

    def timers(self) -> None:
        for timer in self.pm.timers:
            if timer.at is not None:
                source = self.pm.state.field(timer.at)
                if source is None or source.json_type != "string" or source.format != "date-time":
                    self.error("E3", f'timer "{timer.name}" reads "{timer.at}", not a date-time string')
            if timer.after_unit is not None and timer.after_unit not in _UNITS:
                self.error("E3", f'timer "{timer.name}" has the unit "{timer.after_unit}"')

    def payload(self, value: dict, where: str, event: Event | None, command: Command) -> None:
        if value["t"] == "null":
            return
        if value["t"] == "cond":
            self.bind(value["c"], f"{where}: emit {command.name}", event, "E7", "predicate")
            self.payload(value["a"], where, event, command)
            self.payload(value["b"], where, event, command)
            return
        types, given = scope_of(command.data), dict(value["entries"])
        for name, node in given.items():
            if not command.data.has(name):
                self.error("E6", f'{where}: "{name}" is not a field of "{command.name}"')
            self.bind(node, f"{where}: {command.name}.{name}", event, "E7", types.get(name, "value"))
        for declared in command.data:
            if declared.required and not declared.has_default and declared.name not in given:
                self.error("E6", f'{where}: "{command.name}" needs "{declared.name}"')

    def rule(self, plan: ReactionPlan, where: str) -> None:
        reaction, event = plan.reaction, plan.event
        entries = _context(parse(reaction.rule, contexts=True), "the rule")
        for key, value in entries.items():
            if key == "condition":
                plan.condition = value
                self.bind(value, f"{where}: condition", event, "E5", "predicate")
            elif key == "set":
                plan.set = _context(value, "set")
                for name, node in plan.set.items():
                    if name not in self.state:
                        self.error("E5", f'{where}: set names "{name}", not a state property')
                    self.bind(node, f"{where}: set {name}", event, "E7", self.state.get(name, "value"))
            elif key == "emit":
                emit = _context(value, "emit")
                if sorted(emit) != sorted(ref.command for ref in reaction.emits):
                    self.error("E6", f"{where}: emit keys are not exactly the emits commands")
                for ref in reaction.emits:
                    target, sent = self.model.command(ref), emit.get(ref.command)
                    if target is None:
                        self.error("E6", f'{where}: command "{ref.command}" does not exist')
                    if target is None or sent is None:
                        continue
                    if not _is_emit(sent):
                        raise FeelError('an emit value is a context, null, or "if c then ... else ..." of both')
                    self.payload(sent, where, event, target[1])
                    plan.emits.append((*target, sent))
            else:
                self.error("E5", f'{where}: "{key}" is not condition, set or emit')
        if reaction.emits and "emit" not in entries:
            names = ", ".join(f'"{ref.command}"' for ref in reaction.emits)
            self.error("E6", f"{where}: the rule has no emit entry for {names}")

    def reactions(self) -> None:
        declared, triggers = {t.name for t in self.pm.timers}, set()
        for reaction in self.pm.reactions:
            event = self.event(reaction.event) if reaction.event is not None else None
            trigger = f"event:{event.type}" if event is not None else f"timer:{reaction.timer}"
            if trigger in triggers:
                self.error("E4", f"trigger {trigger} appears in more than one reaction")
            triggers.add(trigger)
            for name in (*([] if reaction.timer is None else [reaction.timer]), *reaction.set_timers, *reaction.cancel_timers):
                if name not in declared:
                    self.error("E2", f'timer "{name}" is not declared')
            plan = ReactionPlan(event, reaction)
            try:
                self.rule(plan, f"reaction on {trigger}")
            except FeelError as error:
                self.error("E5", f"reaction on {trigger}: {error}")
                continue
            self.plan.reactions.append(plan)

    def ends(self) -> None:
        for end in self.pm.ends_when:
            try:
                node = parse(end.rule)
            except FeelError as error:
                self.error("E8", f"endsWhen {end.name}: {error}")
                continue
            self.bind(node, f"endsWhen {end.name}", None, "E8", "predicate")
            self.plan.ends.append(node)

    def never_set(self) -> None:
        """A state property that nothing sets is null for ever, so no rule and no timer may read it."""
        given = {self.pm.correlation_field, *(name for r in self.plan.reactions for name in r.set)}
        for name in [f.name for f in self.pm.state if not f.has_default and f.name not in given]:
            # A check leaves what it found in the node, so these get a copy.
            places = [where for node, where, event in self.read
                      if not check(copy.deepcopy(node), self.scope(event))
                      and check(copy.deepcopy(node), self.scope(event, without=name))]
            places += [f'timer "{t.name}"' for t in self.pm.timers if t.at == name]
            for where in dict.fromkeys(places):
                self.error("E10", f'{where}: no reaction sets "{name}" and it has no default')

    def advice(self) -> None:
        reactions = self.plan.reactions
        for start in self.plan.starts:
            if not any(r.event == start for r in reactions):
                self.warning("W1", f"start event {start.type} has no reaction")
        for timer in self.pm.timers:
            if not any(timer.name in r.set_timers for r in self.pm.reactions) \
                    or not any(r.timer == timer.name for r in self.pm.reactions):
                self.warning("W2", f'timer "{timer.name}" is never armed or never handled')
        for aggregate, command, _ in [emit for r in reactions for emit in r.emits]:
            if command.lifecycle is Lifecycle.CREATE:  # a repeated create meets its own stream, so the store refuses it
                continue
            if aggregate.state_machine is None:
                self.warning("W3", f'"{command.name}" may apply twice: its aggregate has no state machine')
            elif _admitted_again(aggregate, command):
                self.warning("W3", f'"{command.name}" may apply twice: its own target state admits it again')
        if self.pm.correlation_field not in self.state:
            self.warning("W4", f'the state does not declare "{self.pm.correlation_field}"')

    def run(self) -> None:
        if self.pm.delivery != "at-least-once" or self.pm.idempotency_owner != "self":
            self.error("E9", "only deliveryGuarantee at-least-once with idempotency.owner self is compiled")
        if self.pm.correlation_source != "event-field":
            self.error("E9", "only correlatedBy.source event-field is known")
        self.plan.starts = [event for ref in self.pm.starts_when if (event := self.event(ref)) is not None]
        self.timers()
        self.reactions()
        self.ends()
        self.never_set()
        self.advice()


def plan(pm: ProcessManager, model: Model) -> tuple[ProcessPlan | None, Findings]:
    """Resolves a process manager and runs the validation of 0006. A prose one gets no plan."""
    planner = _Planner(pm, model)
    if not pm.feel:
        planner.warning("W5", "its rules are prose, so it is not compiled")
        return None, planner.found
    planner.run()
    return planner.plan, planner.found


def active(model: Model) -> list[ProcessManager]:
    return [pm for pm in model.process_managers if pm.feel]


def plans(model: Model) -> list[ProcessPlan]:
    """The process managers of a checked model."""
    return [found for pm in model.process_managers if (found := plan(pm, model)[0]) is not None]


def _name(name: str) -> str:
    return name


def _fn(node: dict, params: str) -> str:
    return f"lambda {params}: {compile_to_python(node, _name)}"


def _test(node: dict, params: str) -> str:
    return f"lambda {params}: {compile_predicate(node, _name)}"


def _payload(node: dict, command: Command) -> str:
    if node["t"] == "cond":
        return f"({_payload(node['a'], command)} if {compile_predicate(node['c'], _name)} else {_payload(node['b'], command)})"
    return "None" if node["t"] == "null" else compile_mapping(node["entries"], {f.name: f for f in command.data}, _name)


def _reaction(plan: ReactionPlan) -> list[str]:
    lines = ["Reaction("]
    if plan.condition is not None:
        lines.append(f'    condition={_test(plan.condition, "state, event")},')
    if plan.set:
        lines.append("    set={" + ", ".join(f"{k!r}: {_fn(v, 'state, event')}" for k, v in plan.set.items()) + "},")
    if plan.reaction.set_timers:
        lines.append(f"    arm={tuple(plan.reaction.set_timers)!r},")
    if plan.reaction.cancel_timers:
        lines.append(f"    cancel={tuple(plan.reaction.cancel_timers)!r},")
    if plan.emits:
        lines.append("    emits=(")
        for aggregate, command, value in plan.emits:
            type_ = f"{command.domain}.{command.aggregate}.{command.name}"
            identity = None if aggregate.free or not command.data.has(aggregate.identity_field) else aggregate.identity_field
            lines.append(f"        Emit({command.name!r}, {type_!r}, {identity!r}, lambda state, event: {_payload(value, command)}),")
        lines.append("    ),")
    return [*lines, ")"]


def _indent(lines: list[str], depth: int) -> list[str]:
    return [" " * depth + line for line in lines]


def definitions_source(model: Model) -> str:
    lines = [
        '"""Process managers (proposal 0006): the compiled reactions, timers and end conditions',
        'that `shared/process_engine.py` runs. Generated from the model; do not edit."""',
        "",
        "from __future__ import annotations",
        "",
        "from shared import feel",
        "from shared.process_manager import Definition, Emit, Reaction",
        "",
        "DEFINITIONS = [",
    ]
    for plan_ in plans(model):
        pm = plan_.pm
        defaults = {f.name: f.default if f.has_default else None for f in pm.state}
        timers = {t.name: ({"at": t.at} if t.at else {"value": t.after_value, "unit": t.after_unit}) for t in pm.timers}
        lines += [
            "    Definition(",
            f"        name={pm.name!r},",
            f"        correlation={pm.correlation_field!r},",
            f"        defaults={_literal(defaults)},",
            f"        starts={sorted({e.type for e in plan_.starts})!r},",
            f"        feed={sorted({e.type for e in plan_.feed})!r},",
            f"        timers={timers!r},",
        ]
        for key, reactions in (("on_event", [r for r in plan_.reactions if r.event is not None]),
                               ("on_timer", [r for r in plan_.reactions if r.event is None])):
            lines.append(f"        {key}={{")
            for reaction in reactions:
                trigger = reaction.reaction.timer if reaction.event is None else reaction.event.type
                body = _reaction(reaction)
                lines += [f"            {trigger!r}: " + body[0], *_indent(body[1:-1], 12), "            " + body[-1] + ","]
            lines.append("        },")
        lines += ["        ends=[", *(f"            {_test(end, 'state')}," for end in plan_.ends), "        ],", "    ),"]
    return "\n".join([*lines, "]"]) + "\n"


def emitted_commands(model: Model) -> list[Command]:
    seen = {(command.bounded_context, command.name): command for p in plans(model) for r in p.reactions for _, command, _ in reversed(r.emits)}
    return list(seen.values())
