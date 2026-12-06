"""Helpers of the generation tests: the metering mini model, the servers' file sets, and an
in-process import of an emitted app whose event store is an in-memory fake."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

from esdm2python import external as x0010
from esdm2python.model import create_model, load_directory

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
_CORE = "schema.esdm.io/core/v1"


def _model(name: str):
    model = create_model(load_directory(EXAMPLES / name / "model"))
    model.outbound, model.inbound, errors = x0010.load_wiring(EXAMPLES / name / "external-systems")
    assert errors == []
    return model


def servers_files(adapter, name: str = "library", **options) -> dict[str, str]:
    """The files of example `name` with its wiring, under generator `options` (e.g. server)."""
    return adapter().generate(_model(name), options).files()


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


# --- an emitted app in process, its event store in memory -----------------------------------


class PreconditionFailed(Exception):
    def __init__(self, which: int = 0) -> None:
        super().__init__(which)
        self.which = which


@dataclass
class Loaded:
    events: list = field(default_factory=list)
    version: str | None = None
    causations: list = field(default_factory=list)


@dataclass(frozen=True)
class Guard:
    boundary: dict
    keys: dict
    judge: object


@dataclass(frozen=True)
class Head:
    subject: str
    head: int  # 0: pristine, -1: populated, else the version it must still be on


class MemoryStore:
    """The store port `shared.write` uses: subjects of (event, cause) pairs, versions 1, 2, ..."""

    @staticmethod
    def classify(error):
        return None

    @staticmethod
    def configuration(error):
        return False

    PreconditionFailed = PreconditionFailed

    def __init__(self) -> None:
        self.subjects: dict[str, list] = {}
        self.appends: list[tuple[str, list, list, str | None]] = []
        self.races = 0  # the next appends that lose to a write in between
        self.race_on = 0  # the precondition they lose on: 0 the subject, n the n-th boundary guard

    def is_subject_pristine(self, subject: str) -> Head:
        return Head(subject, 0)

    def is_subject_on_version(self, subject: str, version: str) -> Head:
        return Head(subject, int(version))

    def is_subject_populated(self, subject: str) -> Head:
        return Head(subject, -1)

    def guard(self, boundary: dict, keys: dict, judge, selector=None) -> Guard:
        return Guard(boundary, keys, judge)

    def load(self, subject: str) -> Loaded:
        stored = self.subjects.get(subject, [])
        return Loaded([e for e, _ in stored], str(len(stored)) if stored else None,
                      [c for _, c in stored if c is not None])

    def append(self, subject, events, preconditions, causation=None, correlation=None) -> None:
        if self.races:
            self.races -= 1
            raise PreconditionFailed(self.race_on)
        for which, head in enumerate(preconditions):
            if isinstance(head, Guard):  # every stored event: a superset the check filters
                head.judge([(e.type, e.data) for stored in self.subjects.values() for e, _ in stored])
                continue
            found = len(self.subjects.get(head.subject, []))
            if (head.head == -1 and found == 0) or (head.head != -1 and found != head.head):
                raise PreconditionFailed(which)
        self.appends.append((subject, list(events), list(preconditions), causation))
        self.subjects.setdefault(subject, []).extend((e, causation) for e in events)


def write_files(root: Path, files: dict[str, str]) -> Path:
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return root


class InProcess:
    """Imports an emitted app's modules from `root`, with `shared.store` replaced by `store`."""

    def __init__(self, root: Path, store: MemoryStore) -> None:
        self.root, self.store = root, store
        self.packages = {p.name for p in root.iterdir() if p.is_dir() and (p / "__init__.py").exists()}
        self.packages |= {p.stem for p in root.glob("*.py")}

    def __enter__(self) -> "InProcess":
        self._forget()
        sys.path.insert(0, str(self.root))
        import importlib

        shared = importlib.import_module("shared")
        sys.modules["shared.store"] = self.store
        shared.store = self.store
        return self

    def module(self, name: str):
        import importlib

        return importlib.import_module(name)

    def __exit__(self, *exc) -> None:
        sys.path.remove(str(self.root))
        self._forget()

    def _forget(self) -> None:
        for name in list(sys.modules):
            if name.split(".")[0] in self.packages:
                del sys.modules[name]
