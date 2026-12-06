"""Process-manager timers, feed and inbox: a tick reads only the instances with a due timer, a
failing step is fed again under the subscription's backoff without counting there (the instance
counts it), the third failure halts that instance alone and parks its trigger, later events of
a halted instance wait in its inbox while other instances go on, and `retry-instance` /
`skip-instance` run it again from there. Each test names the wrong implementation it catches."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from esdm2python.model import create_model, load_directory
from esdm2python.runtime import process_manager as pm_engine
from esdm2python.runtime import subscriptions as rule
from support import definitions_of
from support_c import MemStatuses, MemStore

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


NOW = dt.datetime(2026, 1, 31, 12, tzinfo=dt.timezone.utc)


@pytest.fixture(scope="module")
def trials():
    model = create_model(load_directory(EXAMPLES / "trials" / "model"))
    return pm_engine, definitions_of(model)[0]


def _breaking(definition):
    """The definition with its `subscribed` step failing for an event that carries `bad`."""
    import dataclasses

    reaction = definition.on_event["subscribed"]

    def outcome(state, event, now=None, today=None):
        if (event or {}).get("bad"):
            raise TypeError("unsupported operand")
        return "subscribed"

    failing = dataclasses.replace(reaction, set={"outcome": outcome})
    return dataclasses.replace(definition, on_event={**definition.on_event, "subscribed": failing})


def _event(position: int, name: str, key: str, **data) -> dict:
    return {"position": position, "name": name, "data": {"id": key, **data}, "time": NOW}


def _started(engine, definition, store, *keys: str) -> None:
    for i, key in enumerate(keys, start=1):
        engine.on_event(definition, store, _event(i, "trial-started", key, plan="pro", paid=True))


def _handle(engine):
    # the subscription's handle; the older engine called it `feed`
    return getattr(engine, "handle", None) or engine.feed


def _feed(engine, definition, store, event, registry) -> bool:
    return registry.handle_or_halt("pm_trial_expiry_1", str(event["position"]), event["name"],
                                   lambda: _handle(engine)(definition, store, event))


def test_a_tick_touches_only_the_instance_whose_timer_is_due(trials):
    # catches a tick that walks every live instance to find the due timers
    engine, definition = trials
    store = MemStore()
    for i in range(500):
        started = NOW + dt.timedelta(days=1) if i else NOW - dt.timedelta(days=30)
        engine.on_event(definition, store, {"position": i + 1, "name": "trial-started",
                                            "data": {"id": f"T{i}", "plan": "pro", "paid": True}, "time": started})
    assert sum(1 for r in store.rows.values() if r["next_due"] is not None) == 500
    store.loaded.clear()
    engine.fire_due(definition, store, NOW)
    assert set(store.loaded) == {"T0"}
    assert store.record("T0")["outbox"] and not store.record("T1")["outbox"]
    assert store.rows["T0"]["next_due"] is None  # fired: nothing armed any more


def test_next_due_is_the_earliest_armed_timer_of_a_live_instance(trials):
    engine, _ = trials
    record = {"retired": False, "timers": {"a": {"due": "2026-02-01T00:00:00Z"}, "b": {"due": "2026-01-01T00:00:00Z"}}}
    assert engine.next_due(record) == dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    assert engine.next_due({**record, "retired": True}) is None
    assert engine.next_due({**record, "timers": {}}) is None


def test_a_failing_step_is_fed_again_with_backoff_and_halts_only_its_instance(trials):
    # catches a feed that spins, and one whose failures the subscription counts: three failing
    # steps of one instance halted the whole manager's subscription
    engine, definition = trials
    definition = _breaking(definition)
    store, sleeps = MemStore(), []
    registry = rule.Registry(MemStatuses(), sleep=sleeps.append)
    _started(engine, definition, store, "A", "B")
    bad = _event(3, "subscribed", "A", bad=True)
    assert _feed(engine, definition, store, bad, registry) is True
    assert sleeps == [0.5, 1.0]
    assert registry.halted("pm_trial_expiry_1") is None
    halted = store.record("A")["halted"]
    assert halted["event"] == {"id": "3", "type": "subscribed"} and halted["attempts"] == 3
    assert [e["position"] for e in store.parked("A")] == [3]  # a retry feeds it again first
    assert _feed(engine, definition, store, _event(4, "subscribed", "B"), registry) is True
    assert store.record("B")["state"]["outcome"] == "subscribed"


def test_a_halted_instance_parks_its_later_events_and_others_go_on(trials):
    # catches events of a halted instance passed over (lost for good) or applied out of order
    engine, definition = trials
    definition = _breaking(definition)
    store, registry = MemStore(), rule.Registry(MemStatuses(), sleep=lambda _: None)
    _started(engine, definition, store, "A", "B")
    _feed(engine, definition, store, _event(3, "subscribed", "A", bad=True), registry)
    assert _feed(engine, definition, store, _event(4, "moved-to-free-plan", "A"), registry) is True
    assert _feed(engine, definition, store, _event(5, "moved-to-free-plan", "B"), registry) is True
    assert [e["position"] for e in store.parked("A")] == [3, 4]
    assert store.record("A")["state"]["outcome"] is None and store.record("A")["parked"] is True
    assert store.record("B")["state"]["outcome"] == "free plan"
    assert engine.drain_inbox(definition, store) is False  # halted: its inbox waits
    assert engine.fire_due(definition, store, NOW + dt.timedelta(days=400)) is False  # nor do its timers fire


def test_retry_instance_feeds_the_inbox_again_in_order(trials):
    # catches a retry that clears the halt but leaves the parked events unapplied
    engine, definition = trials
    broken = _breaking(definition)
    store, registry = MemStore(), rule.Registry(MemStatuses(), sleep=lambda _: None)
    _started(engine, broken, store, "A")
    _feed(engine, broken, store, _event(3, "subscribed", "A", bad=True), registry)
    _feed(engine, broken, store, _event(4, "moved-to-free-plan", "A"), registry)
    halt = engine.retry_instance(store, "A")
    assert halt["event"] == {"id": "3", "type": "subscribed"}
    assert engine.drain_inbox(definition, store) is True  # the fixed step runs the inbox
    record = store.record("A")
    # the fixed step ends the instance, so the parked event after it finds no live instance
    assert record["state"]["outcome"] == "subscribed" and record["position"] == 3 and record["retired"]
    assert record["halted"] is None and "parked" not in record and store.parked("A") == []
    assert engine.retry_instance(store, "missing") is None


def test_skip_instance_passes_over_the_event_it_halted_on(trials):
    # catches a skip that keeps the halted event first in the inbox, or one that skips another id
    engine, definition = trials
    definition = _breaking(definition)
    store, registry = MemStore(), rule.Registry(MemStatuses(), sleep=lambda _: None)
    _started(engine, definition, store, "A")
    _feed(engine, definition, store, _event(3, "subscribed", "A", bad=True), registry)
    _feed(engine, definition, store, _event(4, "moved-to-free-plan", "A"), registry)
    assert engine.skip_instance(store, "A", "99") is None
    assert engine.skip_instance(store, "A", "3")["event"]["id"] == "3"
    assert [e["position"] for e in store.parked("A")] == [4]
    assert engine.drain_inbox(definition, store) is True
    assert store.record("A")["state"]["outcome"] == "free plan" and store.parked("A") == []


def test_skip_instance_drops_the_command_it_halted_on(trials):
    # catches a skip that drops the whole outbox, or leaves the instance halted
    engine, definition = trials
    store = MemStore()
    record = engine.new_record(definition, "A")
    record["outbox"] = [{"id": "c1", "command": "move-to-free-plan", "data": {}},
                        {"id": "c2", "command": "move-to-free-plan", "data": {}}]
    store.save(record)
    for _ in range(3):
        engine.dispatch(definition, store, lambda entry: (_ for _ in ()).throw(KeyError("id")), clock=lambda: 1e12)
        for name in ("_WAIT", "_TRIES"):
            getattr(engine, name).clear()
    assert store.record("A")["halted"]["command"]["id"] == "c1"
    assert engine.skip_instance(store, "A", "c2") is None
    assert engine.skip_instance(store, "A", "c1")["command"]["id"] == "c1"
    assert [e["id"] for e in store.record("A")["outbox"]] == ["c2"] and store.record("A")["halted"] is None
