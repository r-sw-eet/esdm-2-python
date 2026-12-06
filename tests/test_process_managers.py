"""Proposal 0006: the emitted definitions of the trials example run through the emitted engine.
Each test names the wrong implementation it catches."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from esdm2python import process_managers as p0006
from esdm2python.adapters.django.adapter import DjangoEventSourcingAdapter
from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from esdm2python.model import create_model, load_directory
from esdm2python.runtime import process_manager as pm_engine
from support import definitions_of
from support_a import InProcess, MemoryStore, write_files

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "trials" / "model"


NOW = dt.datetime(2026, 1, 31, 12, tzinfo=dt.timezone.utc)


class Store(pm_engine.RecordWrites):
    def __init__(self):
        self.rows = {}

    def load(self, key):
        return dict(self.rows[key]) if key in self.rows else None

    def save(self, record):
        self.rows[record["_id"]] = record

    def live(self):
        return [dict(r) for r in self.rows.values() if not r["retired"]]

    def with_outbox(self):
        return [dict(r) for r in self.rows.values() if r["outbox"]]

    def halted(self, limit=None):
        found = [dict(r) for _, r in sorted(self.rows.items()) if r.get("halted")]
        return found if limit is None else found[:limit]

    def with_parked(self):
        return [dict(r) for r in self.rows.values() if r.get("parked")]

    def park(self, key, item):
        self.inbox = getattr(self, "inbox", {})
        self.inbox.setdefault(key, []).append(item)
        return True

    def parked(self, key):
        return list(getattr(self, "inbox", {}).get(key, []))

    def unpark(self, key, position):
        self.inbox[key] = [i for i in self.inbox.get(key, []) if i["position"] != position]


@pytest.fixture(scope="module")
def model():
    return create_model(load_directory(EXAMPLE))


@pytest.fixture()
def engine(model, tmp_path):
    files = DjangoEventSourcingAdapter().generate(model).files()
    with InProcess(write_files(tmp_path / "app", files), MemoryStore()) as app:
        module = app.module("shared.pm_engine")
        return module, definitions_of(model)[0]


def _event(position, name, **data):
    return {"position": position, "name": name, "data": data, "time": NOW}


def test_model_validates(model):
    assert p0006.validate(model) == []
    assert p0006.warnings(model) == []


def test_expired_trial_sends_the_command_once(engine):
    # catches a timer that fires before it is due, or a dispatch that sends a command twice
    module, definition = engine
    store = Store()
    module.on_event(definition, store, _event(1, "trial-started", id="A", plan="pro", paid=True))
    module.fire_due(definition, store, NOW)
    assert store.rows["A"]["outbox"] == []
    module.fire_due(definition, store, NOW + dt.timedelta(seconds=4))
    sent = []
    module.dispatch(definition, store, lambda entry: sent.append(entry) or "accepted")
    module.dispatch(definition, store, lambda entry: sent.append(entry) or "accepted")
    assert [(e["command"], e["data"]) for e in sent] == [("move-to-free-plan", {"id": "A"})]
    assert store.rows["A"]["retired"] is True


def test_subscription_retires_and_cancels(engine):
    # catches an instance that stays live after its end condition, so the timer still fires
    module, definition = engine
    store = Store()
    module.on_event(definition, store, _event(1, "trial-started", id="B", plan="pro", paid=True))
    module.on_event(definition, store, _event(2, "subscribed", id="B", plan="pro"))
    module.fire_due(definition, store, NOW + dt.timedelta(days=1))
    assert store.rows["B"]["retired"] is True and store.rows["B"]["outbox"] == []


def test_redelivery_is_applied_once(engine):
    # catches idempotency by event name instead of position: a replay would re-arm the timer
    module, definition = engine
    store = Store()
    module.on_event(definition, store, _event(5, "trial-started", id="C", plan="pro", paid=True))
    first = store.rows["C"]["timers"]["trial-end"]
    module.on_event(definition, store, _event(5, "trial-started", id="C", plan="pro", paid=True))
    assert store.rows["C"]["timers"]["trial-end"] == first


def test_event_without_live_instance_is_ignored(engine):
    # catches a non-start event that creates an instance
    module, definition = engine
    store = Store()
    module.on_event(definition, store, _event(1, "subscribed", id="D", plan="pro"))
    assert store.rows == {}


def test_unpaid_trial_ends_at_start(engine):
    # catches an end condition checked only on later events
    module, definition = engine
    store = Store()
    module.on_event(definition, store, _event(1, "trial-started", id="E", plan="free", paid=False))
    assert store.rows["E"]["retired"] is True and store.rows["E"]["timers"] == {}


def test_rejected_command_leaves_the_outbox(engine):
    # catches a rejection retried forever (0006 §6: a rejection is final)
    module, definition = engine
    store = Store()
    module.on_event(definition, store, _event(1, "trial-started", id="F", plan="pro", paid=True))
    module.fire_due(definition, store, NOW + dt.timedelta(seconds=4))
    module.dispatch(definition, store, lambda entry: "DomainViolation: not allowed")
    assert store.rows["F"]["outbox"] == []


def test_calendar_month(engine):
    # catches a month taken as 30 days
    module, _ = engine
    assert module.add(dt.datetime(2026, 1, 31, tzinfo=dt.timezone.utc), 1, "month").day == 28


def test_unknown_state_property_is_an_error(model):
    # catches a reaction that sets an undeclared state property passing the lint (E5)
    pm = model.process_managers[0]
    reaction = pm.reactions[0]
    object.__setattr__(reaction, "rule", reaction.rule.replace("paid:", "nosuch:"))
    try:
        assert any("nosuch" in e for e in p0006.validate(model))
    finally:
        object.__setattr__(reaction, "rule", reaction.rule.replace("nosuch:", "paid:"))


@pytest.mark.parametrize("adapter", [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter])
def test_targets_emit_engine_worker_and_cursor_start(model, adapter):
    # catches a worker that never feeds the process manager or never ticks its timers, or a
    # feed that replays the whole history
    files = adapter().generate(model).files()
    assert files["shared/pm_engine.py"] == p0006.ENGINE_SOURCE
    assert '"move-to-free-plan": lambda app, data: app.run_move_to_free_plan(' in files["shared/workers.py"]
    worker = files["shared/management/commands/worker.py"]
    assert "*workers.SUBSCRIPTIONS" in worker and "TICKS = [workers]" in worker
    names = json.loads(files["modules.json"])["names"]["subscriptions"]
    assert {"id": "pm_trial_expiry_1", "kind": "process", "item": "trial-expiry", "start": "end"} in names


def test_naive_store_time_is_utc(engine):
    # catches a naive event time read in the process time zone, which shifts every timer by hours
    module, definition = engine
    store = Store()
    naive = {**_event(1, "trial-started", id="G", plan="pro", paid=True), "time": NOW.replace(tzinfo=None)}
    module.on_event(definition, store, naive)
    assert store.rows["G"]["timers"]["trial-end"]["due"] == "2026-01-31T12:00:03.000Z"
