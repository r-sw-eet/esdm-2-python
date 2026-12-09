"""Policies (proposal 0005), resolved: every handled event sends every command, in the order of `emits`."""

from __future__ import annotations

from dataclasses import dataclass

from . import mapping as mappings
from .feel import FeelError, common_scope, scope_of
from .model import Aggregate, Command, Event, Field, Findings, Model, Policy
from .names import camel
from .rules import CompiledRule, compiled_rules, differs


@dataclass(frozen=True)
class PolicyPlan:
    name: str
    handles: list[tuple[Aggregate, Event]]
    emits: list[tuple[Aggregate, Command]]
    mapping: dict[str, dict]
    constraints: list[CompiledRule]

    def by_name(self, aggregate: Aggregate, event: Event, name: str) -> Field | None:
        """What the default convention gives a command field: nothing beside a mapping, which stands alone."""
        return None if self.mapping else conventional(aggregate, event, name)


def conventional(aggregate: Aggregate, event: Event, name: str) -> Field | None:
    """The event field the default convention of 0005 gives a command field: the one of its name, or the
    identity of the handled aggregate for `<aggregate>Id`."""
    if not aggregate.free and name == camel(aggregate.name) + "Id":
        return event.data.field(aggregate.identity_field)
    return event.data.field(name)


def _may_be_absent(field: Field) -> bool:
    return not field.required or field.has_default


def plan(policy: Policy, model: Model) -> tuple[PolicyPlan, Findings]:
    found = Findings()

    def fail(code: str, message: str) -> None:
        found.errors.append(f'0005 {code}: policy "{policy.name}": {message}')

    handles, emits = [], []
    for ref in policy.handles:
        aggregate, event = model.aggregate(ref.bounded_context, ref.aggregate), model.event(ref)
        if aggregate is None or event is None:
            fail("E7", f'the event "{ref.event}" of "{ref.bounded_context}" does not exist')
        else:
            handles.append((aggregate, event))
    for sent in policy.emits:
        target = model.command(sent)
        if target is None:
            fail("E7", f'the command "{sent.command}" of "{sent.bounded_context}" does not exist')
        else:
            emits.append(target)

    scopes = [scope_of(event.data) for _, event in handles]
    mapping: dict[str, dict] = {}
    if policy.mapping and len(policy.emits) > 1:
        fail("E5", f"a mapping fits one command, the policy sends {len(policy.emits)}")
    elif policy.mapping and emits:
        command = emits[0][1]
        try:
            mapping = mappings.parse(policy.mapping)
        except FeelError as error:
            fail("E4", str(error))
        for key in mapping:
            if not command.data.has(key):
                fail("E1", f'"{key}" is not a field of the command "{command.name}"')
        # Each event on its own, then the common scope: that last check tells the filters their names.
        errors = [e for scope in [*scopes, common_scope(scopes)] for e in mappings.check(mapping, scope, scope_of(command.data))]
        for message in dict.fromkeys(errors):
            fail("E3", message)
        for field in command.data:
            if mapping and not _may_be_absent(field) and field.name not in mapping:
                fail("E2", f'the mapping does not fill "{field.name}", which "{command.name}" requires')
    if not policy.mapping:
        for aggregate, event in handles:
            for _, command in emits:
                for field in command.data:
                    given = conventional(aggregate, event, field.name)
                    if given is None:
                        if not _may_be_absent(field):
                            fail("E2", f'nothing fills "{field.name}" of "{command.name}" when "{event.name}" happens')
                        continue
                    other = differs(given, field)
                    if other is not None:
                        fail("E3", f'"{given.name}" of "{event.name}" {other}, as "{field.name}" of "{command.name}" is')

    rules = compiled_rules(f'policy "{policy.name}"', "constraint", policy.constraints, scopes)
    found.add(rules)
    return PolicyPlan(policy.name, handles, emits, mapping, rules.rules), found


def plans(model: Model) -> list[PolicyPlan]:
    """The policies of a checked model."""
    return [plan(policy, model)[0] for policy in model.policies]
