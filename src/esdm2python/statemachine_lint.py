"""The rules of proposal 0001 over a resolved aggregate. `esdm lint` sees raw files only, so the generator
runs them; the checks of the document itself (E1, E7, E9 for two machines, E10) are in `model.py`."""

from __future__ import annotations

from collections.abc import Iterable

from .lifecycle import Lifecycle
from .model import Aggregate, Findings, StateMachine


def _twice(names: Iterable[str]) -> list[str]:
    names = list(names)
    return [name for name in dict.fromkeys(names) if names.count(name) > 1]


def _creates(aggregate: Aggregate, name: str) -> bool:
    command = aggregate.command(name)
    return command is not None and command.lifecycle is Lifecycle.CREATE


def findings(aggregate: Aggregate, machine: StateMachine) -> Findings:
    found = Findings()

    def fail(code: str, message: str) -> None:
        found.errors.append(f'0001 {code}: state machine "{machine.name}": {message}')

    states = [s.name for s in machine.states]
    finals = [s.name for s in machine.states if s.final]
    moves = [t.event for t in machine.transitions]
    for event in [*moves, *machine.neutral]:
        if aggregate.event(event) is None:
            fail("E2", f'"{event}" is not an event of "{aggregate.name}"')
    for admit in machine.admits:
        if aggregate.command(admit.command) is None:
            fail("E3", f'"{admit.command}" is not a command of "{aggregate.name}"')
    if machine.initial not in states:
        fail("E4", f'the initial state "{machine.initial}" is not declared')
    for transition in machine.transitions:
        if transition.to not in states:
            fail("E4", f'the transition on "{transition.event}" leads to the undeclared state "{transition.to}"')
    for admit in machine.admits:
        for start in admit.from_states:
            if start not in states:
                fail("E4", f'"{admit.command}" starts from the undeclared state "{start}"')
            # a create has no state before it, so its entry says nothing
            if start in finals and not _creates(aggregate, admit.command):
                fail("E5", f'"{admit.command}" starts from the final state "{start}"')
    reachable = {machine.initial, *(t.to for t in machine.transitions)}
    for state in states:
        if state not in reachable:
            fail("E6", f'no transition leads to the state "{state}"')
    for event in _twice(moves):
        fail("E8", f'"{event}" has more than one transition')
    for event in dict.fromkeys(e for e in machine.neutral if e in moves):
        fail("E8", f'"{event}" is neutral and has a transition')
    for command in _twice(a.command for a in machine.admits):
        fail("E9", f'"{command}" stands under admits more than once')
    for state in _twice(states):
        fail("E9", f'the state "{state}" is declared more than once')
    for declared in aggregate.events:
        # A creating event without a transition leads to the initial state.
        if declared.lifecycle is not Lifecycle.CREATE and declared.name not in moves and declared.name not in machine.neutral:
            found.warnings.append(f'0001 W1: state machine "{machine.name}": "{declared.name}" has no transition and is not neutral')
    return found
