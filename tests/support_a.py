"""Helpers of the generation tests: the metering mini model and the servers' file sets."""

from __future__ import annotations

from support import model_of

_CORE = "schema.esdm.io/core/v1"


def servers_files(adapter, name: str = "library", **options) -> dict[str, str]:
    """The files of example `name` with its wiring, under generator `options` (e.g. server)."""
    return adapter().generate(model_of(name), options).files()


def _metering_documents() -> list[dict]:
    """Two contexts: `jobs` (primary, minted-identity source aggregate) and `billing`
    (caller-identity `usage` aggregate + read model), wired by one metering policy."""
    def scope(**kw):
        return {"domain": "metering", **kw}

    id_duration = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "durationSeconds": {"type": "integer"}},
        "required": ["id", "durationSeconds"],
    }
    return [
        {"apiVersion": _CORE, "kind": "domain", "name": "metering"},
        {"apiVersion": _CORE, "kind": "bounded-context", "name": "jobs", "scope": scope()},
        {"apiVersion": _CORE, "kind": "bounded-context", "name": "billing", "scope": scope()},
        {
            "apiVersion": _CORE, "kind": "aggregate", "name": "job",
            "scope": scope(boundedContext="jobs"),
            "identifiedBy": {"source": "state", "field": "id"},
            "state": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "durationSeconds": {"type": "integer", "default": 0}},
                "required": ["id"],
            },
        },
        {
            "apiVersion": _CORE, "kind": "event", "name": "job-started",
            "scope": scope(boundedContext="jobs", aggregate="job"),
            "data": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        },
        {
            "apiVersion": _CORE, "kind": "event", "name": "job-finished",
            "scope": scope(boundedContext="jobs", aggregate="job"),
            "data": id_duration,
        },
        {
            "apiVersion": _CORE, "kind": "command", "name": "start-job",
            "scope": scope(boundedContext="jobs", aggregate="job"),
            "publishes": ["job-started"],
        },
        {
            "apiVersion": _CORE, "kind": "command", "name": "finish-job",
            "scope": scope(boundedContext="jobs", aggregate="job"),
            "data": id_duration,
            "publishes": ["job-finished"],
        },
        {
            "apiVersion": _CORE, "kind": "aggregate", "name": "usage",
            "scope": scope(boundedContext="billing"),
            "identifiedBy": {"source": "state", "field": "id"},
            "state": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "durationSeconds": {"type": "integer", "default": 0}},
                "required": ["id", "durationSeconds"],
            },
        },
        {
            "apiVersion": _CORE, "kind": "event", "name": "usage-recorded",
            "scope": scope(boundedContext="billing", aggregate="usage"),
            "data": id_duration,
        },
        {
            # `record` is no create-verb, so pin create; declaring `id` in the data
            # makes the identity caller-supplied (usage.id = the source job's id)
            "apiVersion": _CORE, "kind": "command", "name": "record-usage",
            "metadata": {"annotations": {"esdm-extensions.io/lifecycle": "create"}},
            "scope": scope(boundedContext="billing", aggregate="usage"),
            "data": id_duration,
            "publishes": ["usage-recorded"],
        },
        {
            "apiVersion": _CORE, "kind": "read-model", "name": "usages",
            "scope": scope(boundedContext="billing"),
            "paradigm": "tabular",
            "schema": id_duration,
            "projections": [{
                "boundedContext": "billing", "aggregate": "usage",
                "event": "usage-recorded",
                "rule": "Insert a row with id and durationSeconds.",
            }],
        },
        {
            "apiVersion": _CORE, "kind": "query", "name": "list-usages",
            "scope": scope(boundedContext="billing"),
            "readModel": "usages",
            "result": {"type": "array", "items": {"type": "object"}},
        },
        {
            "apiVersion": _CORE, "kind": "policy", "name": "meter-finished-job",
            "scope": scope(),
            "handles": [{"boundedContext": "jobs", "aggregate": "job", "event": "job-finished"}],
            "emits": [{"boundedContext": "billing", "aggregate": "usage", "command": "record-usage"}],
        },
        {
            "apiVersion": "schema.esdm.io/given-when-then/v1", "kind": "feature",
            "name": "usage-metering",
            "scope": scope(boundedContext="billing", aggregate="usage"),
            "scenarios": [{
                "name": "record-usage-for-a-job",
                "when": {"command": "record-usage", "data": {"id": "job-1", "durationSeconds": 60}},
                "then": {"events": [{"event": "usage-recorded", "data": {"id": "job-1", "durationSeconds": 60}}]},
            }],
        },
    ]

