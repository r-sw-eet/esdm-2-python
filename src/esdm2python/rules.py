"""The FEEL rules of an aggregate and of a reaction (0002): guards, invariants and constraints, checked
against the schemas of the model, and what an event needs to be filled."""

from __future__ import annotations

from dataclasses import dataclass, field

from .feel import Scope, Type, common_scope, mismatch, read, reads_clock, schema_type, scope_of
from .lifecycle import Lifecycle
from .model import Aggregate, Command, Field, Findings, Model, NamedRule


@dataclass(frozen=True)
class CompiledRule:
    name: str
    node: dict


@dataclass
class Rules(Findings):
    rules: list[CompiledRule] = field(default_factory=list)


def feel_code(node: dict | None, error: str) -> str:
    """The codes of 0002: E1 the text, E2 a name, E3 the types, E4 a predicate that gives no boolean."""
    if node is None or any(part in error for part in (" argument, got", " arguments, got", "takes a literal", "no existing day",
                                                      "literal zero")):
        return "0002 E1"
    if error.startswith("unknown field"):
        return "0002 E2"
    return "0002 E4" if error.startswith("the rule gives") else "0002 E3"


def compiled_rules(where: str, what: str, rules: tuple[NamedRule, ...], scopes: list[Scope]) -> Rules:
    """The named rules of a document that are compiled one by one: FEEL ones are checked, prose ones are named."""
    out = Rules()
    for rule in rules:
        if not rule.feel:
            out.warnings.append(f'0002 W1: {where}: {what} "{rule.name}" is prose, so it is not compiled')
            continue
        # Each scope on its own, then the common one: that last check tells the filters their names.
        each = [error for scope in scopes[1:] and scopes for error in read(rule.rule, scope, "predicate")[1]]
        node, errors = read(rule.rule, common_scope(scopes), "predicate")
        out.errors += [f'{feel_code(node, error)}: {where}: {what} "{rule.name}": {error}'
                       for error in dict.fromkeys([*each, *errors])]
        if node is not None:
            out.rules.append(CompiledRule(rule.name, node))
    return out


# --- aggregates ---


def state_scope(aggregate: Aggregate) -> Scope:
    """What a guard and an invariant of an aggregate can name: its state, and the state of its machine as `status`."""
    machine = aggregate.state_machine
    status = {} if machine is None else {"status": Type("string", values=tuple(s.name for s in machine.states))}
    return {**scope_of(aggregate.state), **status}


def _never_set(aggregate: Aggregate, rule: str) -> list[str]:
    """The state fields a rule reads that nothing ever sets: such a rule would judge null for ever."""
    scope = state_scope(aggregate)
    if read(rule, scope, "predicate")[1]:
        return []
    carried = {f.name for e in aggregate.events if e.lifecycle is not Lifecycle.DELETE for f in e.data}
    names = [f.name for f in aggregate.non_identity_state() if not f.has_default and f.name not in carried
             and not (f.name == "status" and aggregate.state_machine is not None)]
    return [name for name in names if read(rule, {n: t for n, t in scope.items() if n != name}, "predicate")[1]]


def invariants(aggregate: Aggregate) -> Rules:
    """The invariants of an aggregate that are FEEL, in the order of the model."""
    where = f'aggregate "{aggregate.name}"'
    found = compiled_rules(where, "invariant", aggregate.invariants, [state_scope(aggregate)])
    for rule in aggregate.invariants:
        for name in _never_set(aggregate, rule.rule) if rule.feel else ():
            found.errors.append(f'0002 E7: {where}: invariant "{rule.name}": no event sets "{name}" and it has no default')
    found.warnings += [f'0002 W4: {where}: invariant "{rule.name}" reads the clock, so time alone can break it'
                       for rule in found.rules if reads_clock(rule.node)]
    return found


def guard(aggregate: Aggregate, when: str) -> dict:
    """A guard of the state machine, checked and ready to compile."""
    return read(when, state_scope(aggregate), "predicate")[0] or {}


def guard_findings(aggregate: Aggregate) -> Findings:
    """`admits[].when` is always FEEL."""
    found, machine = Findings(), aggregate.state_machine
    for admit in () if machine is None else machine.admits:
        if admit.when is None or machine is None:
            continue
        at = f'state machine "{machine.name}": when of "{admit.command}"'
        node, errors = read(admit.when, state_scope(aggregate), "predicate")
        found.errors += [f"{feel_code(node, error)}: {at}: {error}" for error in errors]
        found.errors += [f'0002 E7: {at}: no event sets "{name}" and it has no default'
                         for name in _never_set(aggregate, admit.when)]
    return found


def _set_by_create(aggregate: Aggregate, name: str) -> bool:
    """Whether the state has a field from the first event on: by its default, or every event that creates carries it."""
    state = aggregate.state.field(name)
    if state is None:
        return False
    if state.has_default or name == "status" and aggregate.state_machine is not None:
        return True
    created = [e.data.field(name) for e in aggregate.events if e.lifecycle is Lifecycle.CREATE]
    return all(f is not None and (f.required or f.has_default) for f in created)


def differs(given: Field, to: Field) -> str | None:
    return mismatch(schema_type(given.schema), schema_type(to.schema))


def event_findings(aggregate: Aggregate) -> Findings:
    """A required event field takes a value of the command, of the state or its default, and nothing else. What
    gives the value has the type of the field, and so has the state field that takes it."""
    found = Findings()
    if aggregate.free:
        return found
    identity = aggregate.identity_field
    for command in aggregate.commands:
        for event in filter(None, map(aggregate.event, command.publishes)):
            for field_ in event.data:
                if field_.name == identity:
                    continue
                given = command.data.field(field_.name)
                source = given or (None if command.is_create else aggregate.state.field(field_.name))
                other = None if source is None else differs(source, field_)
                if other is not None:
                    found.errors.append(f'core: command "{command.name}": "{field_.name}" {other}, as "{event.name}" has it')
                if not field_.required or field_.has_default:
                    continue
                if given is not None and (given.required or given.has_default):
                    continue
                if given is None and not command.is_create and _set_by_create(aggregate, field_.name):
                    continue
                found.errors.append(
                    f'core: command "{command.name}": nothing fills the required "{field_.name}" of "{event.name}"')
    for event in aggregate.events:
        for field_ in event.data:
            target = None if field_.name == identity else aggregate.state.field(field_.name)
            other = None if target is None else differs(field_, target)
            if other is not None:
                found.errors.append(f'core: event "{event.name}": "{field_.name}" {other}, as the state of '
                                    f'"{aggregate.name}" has it')
    return found


# --- rules that do not stop a command while they are broken already ---


def deletes(aggregate: Aggregate, command: Command) -> bool:
    """A command whose events delete the aggregate ends its rules with it."""
    return any(e.lifecycle is Lifecycle.DELETE for e in filter(None, map(aggregate.event, command.publishes)))


def allowed_invariants(aggregate: Aggregate, command: Command) -> list[str]:
    """Of the own aggregate; a create has no state before it that could be broken."""
    if command.is_create or deletes(aggregate, command):
        return []
    return [rule.name for rule in invariants(aggregate).rules if rule.name in command.allowed_while_broken]


def allowance_findings(model: Model, of_boundaries) -> Findings:
    """`of_boundaries` gives the allowed invariants of the boundaries that judge a command."""
    found = Findings()
    for aggregate in model.aggregates():
        for command in aggregate.commands:
            known = [*allowed_invariants(aggregate, command), *of_boundaries(aggregate, command)] \
                if command.allowed_while_broken else []
            found.errors += [f'0002 E8: command "{command.name}": allowed-while-broken names "{name}", which is no invariant '
                             "that judges it" for name in command.allowed_while_broken if name not in known]
    return found
