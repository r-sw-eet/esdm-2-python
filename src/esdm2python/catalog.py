"""What the app tells a domain console about itself (proposal 1003 section 2), served at GET /_dev/catalog."""

from __future__ import annotations

import json

from . import external as x0010
from . import queries as q0008
from .feel import parse
from .model import Aggregate, BoundedContext, Command, Lifecycle, Model, Query, ReadModel, StateMachine


def catalog_json(model: Model) -> str:
    catalog: dict = {"domain": model.domain, "contexts": [_context(model, context) for context in model.bounded_contexts],
                     "policies": sorted(policy.name for policy in model.policies)}
    if model.external_systems:
        catalog["externalSystems"] = x0010.catalog(model)
    return json.dumps(catalog, indent=4) + "\n"


def _context(model: Model, context: BoundedContext) -> dict:
    return {"name": context.name,
            "commands": [_command(aggregate, command) for aggregate in context.aggregates for command in aggregate.commands],
            "queries": [_query(query, context.read_model(query.read_model)) for query in context.queries],
            "readModels": [_read_model(model, context, rm) for rm in context.read_models]}


def _command(aggregate: Aggregate, command: Command) -> dict:
    hints = _hints(aggregate)
    admit = aggregate.state_machine.admit_for(command.name) if aggregate.state_machine is not None else None
    guarded = admit is not None and (admit.from_states or admit.when is not None)
    return {"name": command.name, "lifecycle": command.lifecycle.value, "path": f"/{command.bounded_context}/{command.name}",
            "fields": [{"name": f.name, "type": f.json_type, "feel": hints.get(f.name)} for f in command.data],
            "guard": {"from": list(admit.from_states), "when": admit.when} if admit is not None and guarded else None}


def _query(query: Query, rm: ReadModel | None) -> dict:
    entry = {"name": query.name, "path": f"/{query.bounded_context}/{query.name}", "kind": "get" if query.is_get() else "list",
             "params": q0008.catalog_params(query), "readModel": query.read_model}
    search = q0008.catalog_search(query, rm)
    return entry if search is None else {**entry, "search": search}


def _read_model(model: Model, context: BoundedContext, rm: ReadModel) -> dict:
    key = rm.primary_key()
    listed = next((q for q in context.queries if q.read_model == rm.name and not q.is_get()
                   and not any(p["required"] and p["default"] is None for p in q0008.catalog_params(q))), None)
    return {"name": rm.name,
            "columns": [{"name": c.name, "type": c.json_type, "identity": c.name == key} for c in rm.columns],
            "listPath": f"/{context.name}/{listed.name}" if listed else None,
            "stateMachine": _state_machine(model, rm)}


def _state_machine(model: Model, rm: ReadModel) -> dict | None:
    """The machine of the aggregate the rows come from, when a row carries a status."""
    found = (model.aggregate(p.bounded_context, p.aggregate) for p in rm.projections)
    aggregate = next((a for a in found if a is not None), None)
    if aggregate is None or aggregate.state_machine is None or not rm.columns.has("status"):
        return None
    machine, commands = aggregate.state_machine, {c.name: c for c in aggregate.commands}
    return {"statusColumn": "status", "initial": machine.initial,
            "states": [{"name": s.name, "final": s.final} for s in machine.states],
            "admits": [{"command": a.command, "from": list(a.from_states), "when": a.when,
                        "to": _target(aggregate, machine, commands[a.command]) if a.command in commands else None}
                       for a in machine.admits]}


def _target(aggregate: Aggregate, machine: StateMachine, command: Command) -> str | None:
    """The state a command leads to: its events are applied in their order, so the last one that moves the machine decides."""
    target = None
    for event in filter(None, map(aggregate.event, command.publishes)):
        created = machine.initial if event.lifecycle is Lifecycle.CREATE else None
        target = machine.transition_target(event.name) or created or target
    return target


def _hints(aggregate: Aggregate) -> dict[str, dict]:
    """Per field what the guards compare it with, so that a console can offer inputs that conform to the rules."""
    hints: dict[str, dict] = {}
    for admit in aggregate.state_machine.admits if aggregate.state_machine is not None else ():
        if admit.when is not None:
            _compared(parse(admit.when), admit.when, hints)
    return hints


def _compared(node: dict, rule: str, hints: dict[str, dict]) -> None:
    if node["t"] in ("and", "or"):
        _compared(node["l"], rule, hints)
        _compared(node["r"], rule, hints)
    elif node["t"] == "not":
        _compared(node["e"], rule, hints)
    elif node["t"] == "bin":
        _hint(node["l"], node["r"], rule, hints)
        _hint(node["r"], node["l"], rule, hints)
    elif node["t"] == "in":
        for item in node["list"]:
            _hint(node["e"], item, rule, hints)


def _hint(field: dict, other: dict, rule: str, hints: dict[str, dict]) -> None:
    if field["t"] != "id" or other["t"] not in ("call", "str", "num", "bool"):
        return
    hint = hints.setdefault(field["name"], {"temporal": None, "values": [], "rules": []})
    if other["t"] == "call":
        hint["temporal"] = "datetime" if other["fn"] == "now" else "date"
    else:
        value = str(other["v"]).lower() if other["t"] == "bool" else str(other["v"])
        if value not in hint["values"]:
            hint["values"].append(value)
    if rule not in hint["rules"]:
        hint["rules"].append(rule)
