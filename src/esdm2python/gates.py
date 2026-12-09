"""Every gate of the proposals over a model. All run, so the author sees every finding at once."""

from __future__ import annotations

from pathlib import Path

from . import boundaries as b0007
from . import external as x0010
from . import policies as p0005
from . import process_managers as p0006
from . import queries as q0008
from . import rules, statemachine_lint, value_rules
from .feel import mismatch, schema_type
from .lifecycle import Lifecycle
from .model import Findings, Model, ReadModel, create_model, load_directory


def read(model_dir: Path, options: dict | None = None, wiring: Path | None = None) -> Model:
    """The model of a folder with its wiring files; a ModelError when it cannot be read at all."""
    model = create_model(load_directory(model_dir), options)
    x0010.load_wiring(model_dir, wiring, model)
    return model


def _projection_findings(model: Model, rm: ReadModel) -> Findings:
    """A projection of an event that does not exist would leave its rows as they are, and nobody would know why."""
    found, at, key = Findings(), f'core: read model "{rm.name}"', rm.primary_key()
    pairs = [(projection, model.event(projection)) for projection in rm.projections]
    events = [event for _, event in pairs if event is not None]
    for event in events:
        for field in event.data:
            column = rm.columns.field(field.name)
            other = None if column is None else mismatch(schema_type(field.schema), schema_type(column.schema))
            if other is not None:
                found.errors.append(f'{at}: "{field.name}" of "{event.name}" {other}, as the column of this name is')
    found.errors += [f'{at}: the projected event "{p.event}" does not exist in "{p.bounded_context}"'
                     for p, event in pairs if event is None]
    anchor = next((e for e in events if e.lifecycle is Lifecycle.CREATE), events[0] if events else None)
    for event in events:
        unit = model.aggregate(event.bounded_context, event.aggregate)
        # Rows that the anchor keys by a field of its own are out of reach for an event without that field.
        if anchor is not None and not event.data.has(key) and (unit is not None and unit.free or anchor.data.has(key)):
            found.errors.append(f'{at}: "{event.name}" has no "{key}", so it finds no row')
    return found


def _scenario_findings(model: Model) -> Findings:
    """A command appends exactly the events it publishes; a further one is a cascade, which belongs in a policy."""
    found = Findings()
    for feature in model.features:
        aggregate = model.aggregate(feature.bounded_context, feature.aggregate)
        for scenario in feature.scenarios:
            at = f'core: feature "{feature.name}": scenario "{scenario.name}"'
            command = None if aggregate is None else aggregate.command(scenario.command_name)
            if command is None:
                found.errors.append(f'{at}: the command "{scenario.command_name}" does not exist')
            elif scenario.rejection_reason is None:
                found.errors += [f'{at}: "{command.name}" does not publish "{e.event}"; a further event belongs in a policy'
                                 for e in scenario.then_events if e.event not in command.publishes]
    return found


def findings(model: Model) -> Findings:
    found = Findings()
    found.add(model.findings)
    for aggregate in model.aggregates():
        if aggregate.state_machine is not None:
            found.add(statemachine_lint.findings(aggregate, aggregate.state_machine))
        found.add(rules.guard_findings(aggregate))
        found.add(rules.event_findings(aggregate))
        found.add(rules.invariants(aggregate))
    found.add(value_rules.findings(model))
    planned = b0007.plans(model)
    found.add(rules.allowance_findings(
        model, lambda aggregate, command: [n for names in b0007.allowed(planned, aggregate, command).values() for n in names]))
    found.add(_scenario_findings(model))
    for policy in model.policies:
        found.add(p0005.plan(policy, model)[1])
    for pm in model.process_managers:
        found.add(p0006.plan(pm, model)[1])
    for boundary in model.boundaries:
        found.add(b0007.plan(boundary, model)[1])
    found.add(b0007.bound_command_findings(model))
    for context in model.bounded_contexts:
        for rm in context.read_models:
            found.add(q0008.read_model_findings(rm))
            found.add(_projection_findings(model, rm))
        for query in context.queries:
            rm_ = context.read_model(query.read_model)
            if rm_ is None:
                found.errors.append(
                    f'core: query "{query.name}": the read model "{query.read_model}" does not exist in "{context.name}"')
            else:
                found.add(q0008.query_findings(query, rm_))
    found.add(x0010.plan(model)[1])
    return Findings(list(dict.fromkeys(found.errors)), list(dict.fromkeys(found.warnings)))
