"""Helpers for the subscription-runtime tests: an in-memory status store for the registry, an
in-memory event store module for `shared.write`, and a fixture that imports an emitted app."""

from __future__ import annotations

import importlib
import sys
import types
from dataclasses import dataclass, field

import pytest

from support import files

APP_PACKAGES = ("shared", "cataloging", "circulation", "members", "fines", "listing", "tasks", "jobs", "billing",
                "policies", "process_managers", "config", "dev")


class Lost(Exception):
    """A lost race as the family names it: transient."""

    error_code = "CONCURRENCY_CONFLICT"


class Refused(Exception):
    def details(self) -> dict:
        return {"errorCode": "ILLEGAL_TRANSITION"}


class Statuses:
    """The registry's status store port in memory: `get`, `put`, `rows`, `beat`, `move`."""

    def __init__(self) -> None:
        self.data: dict[str, dict] = {}
        self.puts: list[tuple[str, dict, list]] = []
        self.moves: list[tuple[str, int]] = []

    def get(self, sid: str) -> dict | None:
        row = self.data.get(sid)
        return None if row is None else {**row, "id": sid}

    def put(self, sid: str, fields: dict, unset=()) -> None:
        self.puts.append((sid, dict(fields), list(unset)))
        row = self.data.setdefault(sid, {})
        for name, value in fields.items():
            _set(row, name, value)
        for name in unset:
            _unset(row, name)

    def rows(self) -> list[dict]:
        return [{**row, "id": sid} for sid, row in self.data.items()]

    def move(self, sid: str, position: int) -> None:
        self.moves.append((sid, position))
        row = self.data.setdefault(sid, {})
        row["position"] = max(row.get("position", -1), position)

    def repair(self, sid: str, event_id, fields: dict, position: int | None = None) -> bool:
        row = self.data.get(sid)
        if row is None or row.get("state") != "halted" or row.get("event_id") != event_id:
            return False
        self.put(sid, fields, ["failures"])
        if position is not None:
            self.move(sid, position)
        return True


def _set(row: dict, dotted: str, value) -> None:
    head, _, rest = dotted.partition(".")
    if rest:
        _set(row.setdefault(head, {}), rest, value)
    else:
        row[head] = value


def _unset(row: dict, dotted: str) -> None:
    head, _, rest = dotted.partition(".")
    if rest:
        if isinstance(row.get(head), dict):
            _unset(row[head], rest)
    else:
        row.pop(head, None)


def shown(statuses: Statuses, sid: str) -> tuple:
    row = statuses.data.get(sid, {})
    return row.get("state"), row.get("event_id")


def registry(rule, sleep=None):
    """A registry over in-memory statuses; the pauses it asks for are recorded, not slept."""
    waits: list[float] = []
    return rule.Registry(Statuses(), sleep=sleep or waits.append), waits


# --- an in-memory event store module in the port's shape (proposal 1001 M1) ----------------


@dataclass
class Loaded:
    events: list = field(default_factory=list)
    version: str | None = None
    causations: list = field(default_factory=list)


class MemoryStore:
    """Subjects with playheads; `race(subject)` runs once after a load, before the append."""

    @staticmethod
    def classify(error):
        return None

    @staticmethod
    def configuration(error):
        return False

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.appends: list[list] = []
        self.race = None

    def of(self, subject: str) -> list[dict]:
        return [e for e in self.events if e["subject"] == subject]

    def add(self, subject: str, kind: str, data: dict, causation: str | None = None) -> None:
        self.events.append({"subject": subject, "type": kind, "data": data, "causation": causation})

    def module(self, events_module) -> types.ModuleType:
        store = self
        module = types.ModuleType("shared.store")

        class PreconditionFailed(Exception):
            def __init__(self, which=None) -> None:
                super().__init__(f"precondition {which} failed")
                self.which = which

        def load(subject):
            loaded = Loaded()
            for e in store.of(subject):
                loaded.events.append(events_module.DomainEvent(e["type"], e["data"], e["causation"]))
                if e["causation"]:
                    loaded.causations.append(e["causation"])
            loaded.version = str(len(loaded.events)) if loaded.events else None
            if store.race is not None and loaded.events:
                race, store.race = store.race, None
                race(subject)
            return loaded

        def append(subject, events, preconditions, causation=None, correlation=None):
            store.appends.append(list(preconditions))
            for which, (kind, target, version) in enumerate(preconditions):
                if kind not in ("pristine", "on-version"):
                    continue  # a boundary guard: judged by the store, not modelled here
                mine = store.of(target)
                held = (not mine) if kind == "pristine" else (bool(mine) and str(len(mine)) == version)
                if not held:
                    raise PreconditionFailed(which)
            for e in events:
                store.add(subject, e.type, e.data, causation)

        module.PreconditionFailed = PreconditionFailed
        module.Loaded = Loaded
        module.load, module.append = load, append
        module.is_subject_pristine = lambda subject: ("pristine", subject, None)
        module.is_subject_on_version = lambda subject, version: ("on-version", subject, str(version))
        module.is_subject_populated = lambda subject: ("populated", subject, None)
        module.classify = lambda error: "transient" if isinstance(error, PreconditionFailed) else None
        module.configuration = lambda error: False
        module.head = lambda: len(store.events) - 1
        return module


@pytest.fixture()
def emitted(tmp_path, monkeypatch):
    """`emitted(files, fakes)` writes an emitted app's Python files, puts in-memory modules in
    place (name -> module or a callable taking the importer), and returns `importlib.import_module`."""

    def load(emitted_files: dict[str, str], fakes: dict | None = None):
        for path, text in emitted_files.items():
            if path.endswith(".py"):
                target = tmp_path / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
        for name in list(sys.modules):
            if name.split(".")[0] in APP_PACKAGES:
                monkeypatch.delitem(sys.modules, name)
        monkeypatch.syspath_prepend(str(tmp_path))
        for name, fake in (fakes or {}).items():
            module = fake(importlib.import_module) if callable(fake) and not isinstance(fake, types.ModuleType) else fake
            monkeypatch.setitem(sys.modules, name, module)
            parent, _, child = name.rpartition(".")
            if parent:
                monkeypatch.setattr(importlib.import_module(parent), child, module, raising=False)
        return importlib.import_module

    yield load
    for name in list(sys.modules):
        if name.split(".")[0] in APP_PACKAGES:
            del sys.modules[name]


def memory_app(emitted, adapter, example: str = "library"):
    """The emitted app over a MemoryStore: (store, import_module)."""
    store = MemoryStore()
    imp = emitted(files(adapter, example), {"shared.store": lambda imp: store.module(imp("shared.events"))})
    return store, imp


# --- the subscription runner (shared/feed.py) over an in-memory feed ------------------------


class Feed:
    """A feed in memory for `shared.feed`: `events` in position order; `read_errors` are raised
    by the next reads, one per read, before any event comes."""

    def __init__(self, events_module, rule) -> None:
        self.events_module = events_module
        self.events: list = []
        self.read_errors: list[BaseException] = []
        self.cursors: dict[str, int] = {}
        self.statuses = Statuses()
        self.registry = rule.Registry(self.statuses, sleep=lambda _: None)
        self.statuses.move = lambda sid, at: self.cursors.__setitem__(sid, max(at, self.cursors.get(sid, -1)))

    def event(self, kind: str, data, subject: str = "/s/1"):
        position = len(self.events)
        made = self.events_module.StoreEvent(id=str(position), position=position, type=kind, subject=subject, data=data,
                                        time=self.events_module.parse_time("2026-01-01T00:00:00Z"))
        self.events.append(made)
        return made

    def store_module(self) -> types.ModuleType:
        feed = self
        module = types.ModuleType("shared.store")

        async def observe(after, types_=None):
            import asyncio

            if feed.read_errors:
                raise feed.read_errors.pop(0)
            start = -1 if after is None else after
            yield feed.events_module.CONNECTED
            while True:
                for event in feed.events[start + 1:]:
                    start = event.position
                    yield feed.events_module.Fed(event.position, event)
                await asyncio.sleep(0.01)

        module.observe = observe
        module.classify = lambda error: None
        module.configuration = lambda error: False
        return module

    def cursor_module(self) -> types.ModuleType:
        module = types.ModuleType("shared.cursor")
        module.REGISTRY = self.registry
        module.load = lambda sid: self.cursors.get(sid, -1)
        module.save = lambda sid, at: self.cursors.__setitem__(sid, max(at, self.cursors.get(sid, -1)))
        return module


def run_feed(feed_module, subscription, done, seconds: float = 10.0) -> bool:
    """Run one subscription until `done()` holds or `seconds` pass; then cancel it."""
    import asyncio
    import time

    async def main():
        task = asyncio.ensure_future(feed_module.run(subscription))
        deadline = time.time() + seconds
        while time.time() < deadline and not done():
            await asyncio.sleep(0.02)
        task.cancel()

    asyncio.run(main())
    return done()


def feed_app(emitted, adapter, example: str = "library"):
    """The emitted subscription runner over a Feed: (feed, feed module, import_module)."""
    holder: dict = {}

    def store(imp):
        holder["feed"] = Feed(imp("shared.events"), imp("shared.subscriptions"))
        return holder["feed"].store_module()

    imp = emitted(files(adapter, example), {"shared.store": store,
                                            "shared.cursor": lambda imp: holder["feed"].cursor_module()})
    return holder["feed"], imp("shared.feed"), imp
