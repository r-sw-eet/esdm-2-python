"""Proposal 0001 "esdm lint rules this enables": the rule set over a resolved aggregate state machine.

The core `esdm lint` sees raw files only, so the generator runs these on the resolved model.
"""

from __future__ import annotations

from .model import Aggregate, Model, StateMachine


def state_machine_rule_errors(aggregate: Aggregate, machine: StateMachine) -> list[str]:
    """Every rule violation as `0001 <severity> <aggregate>: <message>`, errors before warnings."""
    errors: list[str] = []
    warnings: list[str] = []

    def at(severity: str, message: str) -> str:
        return f"0001 {severity} {aggregate.name}.{aggregate.name}: {message}"

    where = "" if aggregate.bounded_context == "default" else f" in {aggregate.bounded_context}"
    state_names = [s.name for s in machine.states]
    event_names = [e.name for e in aggregate.events]
    command_names = [c.name for c in aggregate.commands]

    if machine.initial not in state_names:
        errors.append(at("error", f'initial state "{machine.initial}" is not declared{where}'))

    for transition in machine.transitions:
        if transition.event not in event_names:
            errors.append(at("error", f'transition "on: {transition.event}" names an event the aggregate does not emit'))
        if transition.to not in state_names:
            errors.append(at("error", f'transition "on: {transition.event}" targets undeclared state "{transition.to}"'))

    final_states = [s.name for s in machine.states if s.final]
    for admit in machine.admits:
        if admit.command not in command_names:
            errors.append(at("error", f'admit "{admit.command}" names a command the aggregate does not have'))
        for start in admit.from_states:
            if start not in state_names:
                errors.append(at("error", f'admit "{admit.command}" starts from undeclared state "{start}"'))
            if start in final_states:
                errors.append(at("error", f'admit "{admit.command}" starts from final state "{start}"'))

    reachable = {machine.initial, *(t.to for t in machine.transitions)}
    for state in machine.states:
        if state.name not in reachable:
            errors.append(at("error", f'state "{state.name}" is unreachable from "{machine.initial}"'))

    emitted = {event for command in aggregate.commands for event in command.publishes}
    for event in aggregate.events:
        if event.name in emitted and not any(t.event == event.name for t in machine.transitions):
            warnings.append(at("warning", f'event "{event.name}" appears in no transition and is not declared state-neutral'))

    seen: dict[str, int] = {}
    for transition in machine.transitions:
        seen[transition.to] = seen.get(transition.to, 0) + 1
    for to, count in seen.items():
        if count > 1:
            warnings.append(at("warning", f'{count} unconditional transitions target "{to}"'))

    return errors + warnings


def validate(model: Model, strict: bool) -> tuple[list[str], list[str]]:
    """(errors, warnings) of every aggregate's state machine; `strict` makes every warning an error."""
    errors: list[str] = []
    warnings: list[str] = []
    for aggregate in model.aggregates():
        if aggregate.state_machine is None:
            continue
        for finding in state_machine_rule_errors(aggregate, aggregate.state_machine):
            if finding.startswith("0001 warning "):
                warnings.append(finding.removeprefix("0001 warning "))
            else:
                errors.append(finding.removeprefix("0001 error "))
    if strict:
        return errors + warnings, []
    return errors, warnings
