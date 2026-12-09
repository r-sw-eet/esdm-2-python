"""Models a test writes itself, as documents of one domain `lab` with one context `work`."""

from __future__ import annotations

import json

CORE = "schema.esdm.io/core/v1"
STRING = {"type": "string"}
SCOPE = {"domain": "lab", "boundedContext": "work"}


def _annotated(annotations: dict | None) -> dict:
    return {"metadata": {"annotations": {f"esdm-extensions.io/{name}": value for name, value in annotations.items()}}} if annotations else {}


def _object(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required}


def aggregate(name: str, fields: dict | None = None) -> dict:
    return {"apiVersion": CORE, "kind": "aggregate", "name": name, "scope": SCOPE, "identifiedBy": {"source": "state", "field": "id"},
            "state": _object({"id": STRING, **(fields or {})}, ["id"])}


def event(of: str, name: str, fields: dict | None = None, annotations: dict | None = None, kind: str = "event") -> dict:
    return {"apiVersion": CORE, "kind": kind, "name": name, **_annotated(annotations), "scope": {**SCOPE, "aggregate": of},
            "data": _object({"id": STRING, **(fields or {})}, ["id"])}


def command(of: str, name: str, publishes: str, fields: dict | None = None, annotations: dict | None = None) -> dict:
    return {**event(of, name, fields, annotations, "command"), "publishes": [publishes]}


def at(of: str, **rest) -> dict:
    return {"boundedContext": "work", "aggregate": of, **rest}


def read_model(name: str, columns: dict, projections: list[dict], required: list[str] | None = None) -> dict:
    return {"apiVersion": CORE, "kind": "read-model", "name": name, "scope": SCOPE, "paradigm": "tabular",
            "schema": _object(columns, list(columns) if required is None else required), "projections": projections}


def policy(name: str, on: dict, send: dict, annotations: dict | None = None) -> dict:
    return {"apiVersion": CORE, "kind": "policy", "name": name, **_annotated(annotations), "scope": {"domain": "lab"},
            "deliveryGuarantee": "at-least-once", "idempotency": {"owner": "self", "strategy": "The causation id of the command."},
            "handles": [on], "emits": [send]}


def process_manager(name: str, state: dict, on: dict, rule: str, ends: str, emits: list[dict] | None = None) -> dict:
    """Starts on the event it reacts to and is correlated by its id."""
    return {"apiVersion": CORE, "kind": "process-manager", "name": name, **_annotated({"lang": "feel"}), "scope": {"domain": "lab"},
            "deliveryGuarantee": "at-least-once", "idempotency": {"owner": "self", "strategy": "The position of the event."},
            "correlatedBy": {"source": "event-field", "field": "id"}, "state": {"type": "object", "properties": {"id": STRING, **state}},
            "startsWhen": [on], "endsWhen": [{"name": "over", "condition": ends}],
            "reactions": [{"when": on, **({"emits": emits} if emits else {}), "rule": rule}]}


def model_of(*documents: dict) -> str:
    """The model as one file; JSON is YAML."""
    every = [{"apiVersion": CORE, "kind": "domain", "name": "lab"}, {"apiVersion": CORE, "kind": "bounded-context", "name": "work", "scope": {"domain": "lab"}},
             *documents]
    return "\n---\n".join(json.dumps(document, indent=2) for document in every) + "\n"
