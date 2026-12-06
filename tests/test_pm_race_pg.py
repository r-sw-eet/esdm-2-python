"""A process-manager step that lands while dispatch has a command out, against the real instance
store (MongoDB) of an emitted app. Unguarded, dispatch saves the instance from a copy loaded
before the step committed and overwrites it (a lost timer, outbox entry or position); the worker
guards every step, firing and dispatch with the instance's lock. Needs ESDM2PYTHON_TEST_PG and
ESDM2PYTHON_TEST_MONGO (see tests/support.py)."""

from __future__ import annotations

import pytest

import support
from esdm2python.adapters.django import DjangoEventSourcingAdapter
from support_c import run_app_driver

pytestmark = support.needs_pg

DRIVER = r'''
import json, threading
from shared import pm_engine, workers

definition = workers.PROCESS_MANAGERS[0]


def lock(key):
    return workers.instance_lock(f"{definition.name}:{key}")


def race(key, guard):
    store = workers.InstanceStore(definition.name)
    record = pm_engine.new_record(definition, key)
    record["outbox"] = [{"id": "c1", "command": "remind-borrower", "data": {}}]
    store.save(record)

    def step():  # a feed step, under the instance's lock as the worker runs it
        with lock(key):
            row = store.load(key)
            row["timers"]["overdue"] = {"armingId": "a1", "due": "2099-01-08T17:00:00+00:00"}
            store.save(row)

    load, raced = store.load, []

    def racing_load(k):
        row = load(k)
        if not raced:  # dispatch's own load, after the command went out: the step lands now
            raced.append(threading.Thread(target=step))
            raced[0].start()
            raced[0].join(0.3)
        return row

    store.load = racing_load
    pm_engine.dispatch(definition, store, lambda entry: "accepted", guard=guard)
    raced[0].join()
    store.load = load
    return store.load(key)


old, new = race("old", None), race("new", lock)
calls = {}
for name in ("fire_due", "dispatch", "drain_inbox"):
    def spy(*args, name=name, **kwargs):
        calls[name] = sorted(kwargs)
        return False
    setattr(pm_engine, name, spy)
workers.tick()
print(json.dumps({"old": [bool(old["timers"]), old["outbox"]], "new": [bool(new["timers"]), new["outbox"]],
                  "tick": calls}))
'''


@pytest.fixture(scope="module")
def result(tmp_path_factory) -> dict:
    return run_app_driver(tmp_path_factory.mktemp("pmrace"), DjangoEventSourcingAdapter, DRIVER)


def test_the_unguarded_dispatch_loses_the_step_that_landed_meanwhile(result):
    # catches a harness that never interleaves: the unguarded dispatch overwrites the armed timer
    assert result["old"] == [False, []]


def test_the_guarded_dispatch_keeps_the_step_and_clears_the_outbox(result):
    # catches a dispatch that saves the instance from a copy loaded before the step committed
    assert result["new"] == [True, []]


def test_the_worker_tick_runs_every_engine_round_under_the_instance_lock(result):
    # catches a tick that fires, sends or drains without the lock its feed steps hold, or sends
    # without telling a transient failure from a real one
    assert all("guard" in kwargs for kwargs in result["tick"].values())
    assert set(result["tick"]) == {"fire_due", "dispatch", "drain_inbox"}
    assert "transient" in result["tick"]["dispatch"]
