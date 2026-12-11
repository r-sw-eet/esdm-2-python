"""`modules.json` of an emitted app (proposal 1001 section 5): every module of the map with
the files that hold it and its functions, the model items and the operator-visible names."""

from __future__ import annotations

import json

from ... import __version__
from ... import boundaries as b0007
from ... import external as x0010
from ... import process_managers as p0006
from ... import queries as q0008
from ... import subscriptions as s0000
from ...model import Model, known
from ...names import snake

FORMAT = "esdm-extensions.io/modules/v1"
BLUEPRINT = "0.3.1"

# neutral function names per fixed module, with the concern that makes them required (1001 5.2)
FUNCTIONS: dict[str, dict[str, str]] = {
    "store": {"load": "always", "append": "always", "observe": "always", "head": "always", "query": "boundary",
              "probe": "always", "recent": "always", "classify": "always"},
    "write": {"create": "always", "mutate": "always", "mutate_checked": "boundary", "backoff": "always",
              "assert_safe_id": "always", "minted_id": "always", "replayed": "always"},
    "errors": {"subject_not_pristine": "always", "concurrency_conflict": "always", "concurrent_write": "boundary",
               "illegal_transition": "always", "guard_violation": "always", "invariant_violation": "boundary",
               "invalid_id": "always", "invalid_input": "always", "is_transient": "always", "is_refusal": "always",
               "is_misconfigured": "always", "to_http": "always"},
    "failure": {"classify": "always", "delay": "always", "handle_or_halt": "always", "value_or_halt": "always",
                "read_or_halt": "always"},
    "registry": {"register": "always", "retrying": "always", "passed": "always", "failed": "always", "halt": "always",
                 "halt_process": "always", "retry": "always", "skip": "always", "statuses": "always",
                 "halted": "always", "halted_processes": "always", "degraded": "always"},
    "cursor": {"load": "always", "save": "always", "ensure": "always", "carry_over": "always"},
    "subscription": {"run": "always", "window.admit": "always", "window.done": "always", "lanes.queue": "always"},
    "reaction": {"causation_id": "always", "minted_id": "always"},
    "process": {"key": "process", "on_event": "process", "on_timer": "process", "outbox_id": "process",
                "handle": "process", "commit": "process", "dispatch": "process", "tick": "process", "park": "process",
                "retry_instance": "process", "skip_instance": "process", "halted_instances": "process"},
    "rows": {"upsert": "always", "delete": "always", "find": "always", "page": "always", "distinct": "always",
             "candidates": "search", "ensure_indexes": "always"},
    "query": {"parse_params": "always", "run": "always", "reindex": "always", "words": "always",
              "sort_copy": "always", "stem": "search", "osa_distance": "search", "distance_m": "search"},
    "boundary": {"plan": "boundary", "check": "boundary", "guard": "boundary", "refuse": "boundary"},
    "app": {"main": "always", "probe_stores": "always", "health": "always", "health_subscriptions": "always",
            "dev_catalog": "always", "dev_bpmn": "always", "dev_events": "always", "ops_status": "always",
            "ops_retry": "always", "ops_skip": "always", "ops_retry_instance": "always",
            "ops_skip_instance": "always", "send": "external", "run_effects": "external",
            "signature_ok": "external", "fingerprint": "external", "seen": "external", "remember": "external"},
}


def _symbol(neutral: str) -> str:
    """Snake case: a dotted name is a type and a method (`window.admit` is `Window.admit`)."""
    if "." in neutral:
        kind, method = neutral.split(".", 1)
        return "".join(part.capitalize() for part in kind.split("_")) + "." + method
    return neutral


def _concerns(model: Model) -> set[str]:
    held = {"always"}
    if p0006.active(model):
        held.add("process")
    if b0007.active(model):
        held.add("boundary")
    if model.external_systems:
        held.add("external")
    if any(q0008.searched(c.queries, rm) for c in model.bounded_contexts for rm in c.read_models):
        held.add("search")
    return held


def _functions(module: str, held: set[str]) -> dict[str, str]:
    return {name: _symbol(name) for name, concern in FUNCTIONS[module].items() if concern in held}


def document(adapter, model: Model) -> str:
    held = _concerns(model)
    policies = adapter._policies
    primary = next((c for c in model.bounded_contexts if c.aggregates), None)
    workers = ["shared/workers.py"] if (adapter._worker_names(model) or adapter._has_inbound(model)
                                        or p0006.active(model)) else []
    files = {
        "store": ["shared/store.py"],
        "write": ["shared/write.py"],
        "errors": ["shared/errors.py"],
        "failure": ["shared/subscriptions.py"],
        "registry": ["shared/subscriptions.py", "shared/cursor.py", "shared/app.py",
                     *(["shared/process_engine.py"] if p0006.active(model) else [])],
        "cursor": ["shared/cursor.py"],
        "subscription": ["shared/feed.py", "shared/keyed.py"],
        "reaction": ["shared/reaction.py"],
        "process": ["shared/process_manager.py", "shared/process_engine.py", *workers] if p0006.active(model) else [],
        "rows": ["shared/rows.py", "shared/mongo.py", *(f"{c.name}/projections.py" for c in model.bounded_contexts if c.read_models)],
        "query": ["shared/query.py"],
        "boundary": ["shared/boundaries.py", "shared/store.py"] if b0007.active(model) else [],
        "app": ["shared/app.py", "shared/health.py", "dev/views.py",
                *(["shared/external.py", *workers] if x0010.active(model) else [])],
    }
    modules: dict[str, dict] = {}
    for module, listed in files.items():
        functions = _functions(module, held)
        modules[module] = {"files": listed if functions else [], "functions": functions}
    for context in model.bounded_contexts:
        for aggregate in context.aggregates:
            functions = {name: name for name in ["evolve", "fold", "admit", "subject"]}
            functions |= {f"decide_{snake(c.name)}": f"decide_{snake(c.name)}" for c in aggregate.commands}
            functions |= {f"run_{snake(c.name)}": adapter._run_name(c) for c in aggregate.commands}
            modules[f"aggregate.{aggregate.name}"] = {
                "files": [f"{context.name}/aggregates/{adapter._aggregate_module(aggregate)}.py",
                          f"{known(primary).name}/application.py"],
                "functions": functions,
            }
        for rm in context.read_models:
            names = [f"key_{snake(rm.name)}", f"project_{snake(rm.name)}"]
            modules[f"projection.{rm.name}"] = {"files": [f"{context.name}/projections.py"],
                                                "functions": {n: n for n in names}}
    for policy in policies:
        names = [f"key_{snake(policy.name)}", f"on_{snake(policy.name)}"]
        modules[f"policy.{policy.name}"] = {"files": ["policies.py"], "functions": {n: n for n in names}}
    return json.dumps({
        "format": FORMAT,
        "generator": "esdm-2-python",
        "generatorVersion": __version__,
        "blueprint": BLUEPRINT,
        "target": adapter.store["slug"],
        "language": "python",
        "eventStore": adapter.store["module_store"],
        "readStore": "mongodb",
        "app": model.domain,
        "model": _model(model, policies),
        "modules": modules,
        "names": _names(adapter, model, policies),
    }, indent=2) + "\n"


def _model(model: Model, policies: list) -> dict:
    return {
        "aggregates": [{"name": a.name, "commands": sorted(c.name for c in a.commands)}
                       for a in sorted(model.aggregates(), key=lambda a: a.name)],
        "readModels": [{"name": rm.name, "search": bool(q0008.searched(c.queries, rm))}
                       for c in model.bounded_contexts for rm in sorted(c.read_models, key=lambda r: r.name)],
        "policies": sorted(p.name for p in policies),
        "processManagers": sorted(pm.name for pm in p0006.active(model)),
        "eventHandlers": sorted(x0010.handler_names(model)),
        "boundaries": sorted(b.name for b in model.boundaries),
        "externalSystems": sorted(s.name for s in model.external_systems),
    }


def _names(adapter, model: Model, policies: list) -> dict:
    subscriptions = [{"id": s0000.read_model_id(rm.name), "kind": "projection", "item": rm.name, "start": "beginning"}
                     for c in model.bounded_contexts for rm in c.read_models]
    subscriptions += [{"id": s0000.policy_id(p.name), "kind": "policy", "item": p.name, "start": "end"}
                      for p in policies]
    subscriptions += [{"id": s0000.process_manager_id(pm.name), "kind": "process", "item": pm.name, "start": "end"}
                      for pm in p0006.active(model)]
    subscriptions += [{"id": s0000.handler_id(h), "kind": "handler", "item": h, "start": "end"}
                      for h in x0010.handler_names(model)]
    names = {
        "subscriptions": subscriptions,
        "collections": {
            "subscriptions": "subscriptions",
            "inboundCalls": "inbound_calls",
            "rows": {rm.name: adapter._rm_table(rm) for c in model.bounded_contexts for rm in c.read_models},
            "processInstances": {pm.name: f"pm_{snake(pm.name)}" for pm in p0006.active(model)},
            "processInbox": {pm.name: f"pm_{snake(pm.name)}_inbox" for pm in p0006.active(model)},
        },
        "roles": ["api", "worker", "all"],
        "services": ["eventstore", "readstore", "api", "worker"],
        "ops": ["status", "retry", "skip", "retry-instance", "skip-instance"],
        "healthStatus": ["httpApi", "eventStore", "readStore", "subscriptions", "processes", "worker"],
    }
    if adapter.store["module_store"] == "postgresql":
        names["eventStore"] = {"table": "eventstore", "appendLock": 4711, "notifyChannel": "eventstore"}
    return names
