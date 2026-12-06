"""Every write to a process-manager instance is a targeted update of the fields its lane owns
(blueprint R6-2, R6-3). A step lands only on a live instance and gives up after COMMIT_RACES
lost races with a transient failure; dispatch pulls a sent command and counts a failed one in
place; park, drain and ops touch only their own fields. No lane saves the whole record, so
none can undo what another lane wrote between its read and its write."""

from __future__ import annotations

import copy
import dataclasses
import itertools

import pytest
import support
from support_c import MemStore, run_app_driver
from test_pm_step_commit import DEFINITION, KEY, OPENED, _event

from esdm2python.adapters.django import (
    DjangoEventSourcingAdapter,
    DjangoEventSourcingDbAdapter,
)
from esdm2python.runtime import process_manager as pm
from esdm2python.runtime import subscriptions as rule

CHARGE = f"loan:{KEY}:11:0"
HALT = {"command": None, "event": None, "error": "x", "attempts": 3, "since": "2026-01-01T00:00:00.000Z"}


class LaneStore(MemStore):
    """The document store's contract in memory: a lane write changes the stored row in one step.
    `meanwhile` is another lane's write: it lands at the next touch of the store, after a `load`
    has read (the copy it hands out is stale) and before a lane write reads (that write sees it)."""

    def __init__(self) -> None:
        super().__init__()
        self.meanwhile = None
        self.parked_meanwhile = None

    def _other(self, attribute: str) -> None:
        other = getattr(self, attribute)
        setattr(self, attribute, None)
        if other is not None:
            other(self)

    def load(self, key: str) -> dict | None:
        row = super().load(key)
        self._other("meanwhile")
        return row

    def parked(self, key: str) -> list[dict]:
        items = super().parked(key)
        self._other("parked_meanwhile")
        return items

    def _read(self, key: str) -> dict | None:
        self._other("meanwhile")
        row = self.rows.get(key)
        return None if row is None else copy.deepcopy(row["record"])

    def _write(self, record: dict) -> None:
        MemStore.save(self, record)


class FieldStore(LaneStore):
    """A LaneStore on which a whole-record save, left to the boot migration, fails the test."""

    def save(self, record: dict) -> None:
        raise AssertionError(f"a lane saved the whole record {record['_id']}")


def _raw(store: MemStore, **fields) -> None:
    MemStore.save(store, {**store.record(KEY), **fields})


def _raw_park(store: MemStore, position: int) -> None:
    MemStore.park(store, KEY, _event(position, "returned"))
    _raw(store, parked=True)


def _opened(store: LaneStore) -> LaneStore:
    assert pm.on_event(DEFINITION, store, OPENED)
    return store


def _refuse(entry: dict) -> str:
    raise RuntimeError("the target is down")


def _halted_on_charge(store: LaneStore, clock) -> None:
    assert pm.on_event(DEFINITION, store, _event(11, "overdue"))
    for _ in range(pm.DETERMINISTIC_ATTEMPTS):
        pm.dispatch(DEFINITION, store, _refuse, clock=clock)
    assert store.record(KEY)["halted"]["command"]["id"] == CHARGE


def _clock():
    return itertools.count(10**9, 1000).__next__


# ---- R6-2 (a): both step guards require the instance live ------------------------------------------


def test_an_event_step_parks_when_a_halt_lands_after_its_read():
    # catches an event guard without the live check: the step applies to a halted instance
    store = _opened(LaneStore())
    store.meanwhile = lambda s: _raw(s, halted=HALT)
    assert pm.on_event(DEFINITION, store, _event(11, "overdue"))
    record = store.record(KEY)
    assert (record["position"], record["outbox"], record.get("parked")) == (10, [], True)
    assert [item["position"] for item in store.parked(KEY)] == [11]


def test_a_timer_step_fires_nothing_when_a_halt_lands_after_its_read():
    # catches a timer guard without the live check: the firing queues its command on a halted instance
    store = _opened(LaneStore())
    due = pm._parse(store.record(KEY)["timers"]["remind"]["due"])
    store.meanwhile = lambda s: _raw(s, halted=HALT)
    pm.fire_due(DEFINITION, store, now=due)
    record = store.record(KEY)
    assert (record["outbox"], list(record["timers"])) == ([], ["remind"])


# ---- R6-2 (c): an event step rereads at most COMMIT_RACES times, then fails transient --------------


class LosingStore(LaneStore):
    """Every commit meets an instance another worker moved first."""

    def __init__(self) -> None:
        super().__init__()
        self.commits = 0

    def commit(self, record: dict, commands: list, guard) -> bool:
        self.commits += 1
        if self.commits > 100:
            raise RuntimeError("the step never gives up the race")
        return False


def test_an_event_that_keeps_losing_the_race_fails_transient_after_commit_races():
    # catches an unbounded reread loop, and a race that counts toward a halt
    store = LosingStore()
    with pytest.raises(Exception) as raised:
        pm.on_event(DEFINITION, store, OPENED)
    assert type(raised.value).__name__ == "CommitRaced"
    assert store.commits == 16
    assert rule.classify(raised.value) == rule.TRANSIENT


# ---- R6-3: no lane writes the whole instance record ---------------------------------------------------


def test_no_lane_saves_the_whole_record():
    # catches dispatch, the dispatch strike and halt, park, ops retry and drain saving the record they read
    store, clock = _opened(FieldStore()), _clock()
    _halted_on_charge(store, clock)
    assert pm.on_event(DEFINITION, store, _event(12, "returned"))
    assert store.record(KEY)["parked"] is True
    assert pm.retry_instance(store, KEY) is not None
    sent = []
    pm.dispatch(DEFINITION, store, lambda entry: sent.append(entry["id"]) or "accepted", clock=clock)
    assert pm.drain_inbox(DEFINITION, store)
    record = store.record(KEY)
    assert sent == [CHARGE]
    assert (record["position"], record["state"]["outcome"], record["outbox"]) == (12, "returned", [])
    assert [record.get(f) for f in ("parked", "halted", "failures")] == [None, None, None]
    assert store.parked(KEY) == []


def test_ops_skip_of_a_command_writes_only_the_halt_the_counts_and_the_outbox_entry():
    # catches skip-instance saving the record it read
    store, clock = _opened(FieldStore()), _clock()
    _halted_on_charge(store, clock)
    assert pm.skip_instance(store, KEY, CHARGE) is not None
    record = store.record(KEY)
    assert (record["outbox"], record["halted"], record.get("failures")) == ([], None, None)


def test_ops_skip_of_a_timer_drops_the_arming_and_its_due_time():
    # catches skip-instance saving the record, and an arming dropped while nextDue still names it
    broken = pm.Reaction(emits=("remind-borrower",), emit={"remind-borrower": lambda state, data, **_: 1 / 0})
    failing = dataclasses.replace(DEFINITION, on_timer={"remind": broken})
    store = _opened(FieldStore())
    arming = store.record(KEY)["timers"]["remind"]
    for _ in range(pm.DETERMINISTIC_ATTEMPTS):
        pm.fire_due(failing, store, now=pm._parse(arming["due"]))
    assert store.record(KEY)["halted"]["event"]["id"] == arming["armingId"]
    assert pm.skip_instance(store, KEY, arming["armingId"]) is not None
    record = store.record(KEY)
    assert (record["timers"], record["nextDue"], record["halted"]) == ({}, None, None)


def test_a_failed_send_keeps_a_command_a_step_queued_meanwhile():
    # catches the dispatch strike saving the record it loaded: the step's command is lost
    store, clock = _opened(LaneStore()), _clock()
    assert pm.on_event(DEFINITION, store, _event(11, "overdue"))
    store.meanwhile = lambda s: pm.on_event(DEFINITION, s, _event(13, "overdue"))
    pm.dispatch(DEFINITION, store, _refuse, clock=clock)
    record = store.record(KEY)
    assert ([e["id"] for e in record["outbox"]], record["failures"]) == ([CHARGE, f"loan:{KEY}:13:0"], 1)


def test_a_park_does_not_halt_again_an_instance_ops_retried_meanwhile():
    # catches park saving the halted record it read over the retry
    store = _opened(LaneStore())
    _raw(store, halted=HALT)
    store.meanwhile = lambda s: pm.retry_instance(s, KEY)
    assert pm.on_event(DEFINITION, store, _event(12, "returned"))
    record = store.record(KEY)
    assert (record["halted"], record.get("parked")) == (None, True)


def test_ops_retry_keeps_an_event_parked_meanwhile():
    # catches retry-instance saving the record it read: the parked mark is lost, the event stranded
    store = _opened(LaneStore())
    _raw(store, halted=HALT)
    store.meanwhile = lambda s: _raw_park(s, 12)
    assert pm.retry_instance(store, KEY) is not None
    record = store.record(KEY)
    assert (record["halted"], record.get("parked")) == (None, True)


def test_a_drain_keeps_the_mark_of_an_event_parked_while_it_found_the_inbox_empty():
    # catches drain clearing `parked` by a save of the record it read
    store = _opened(LaneStore())
    _raw(store, parked=True)
    store.parked_meanwhile = lambda s: _raw_park(s, 12)
    pm.drain_inbox(DEFINITION, store)
    assert (store.record(KEY).get("parked"), [item["position"] for item in store.parked(KEY)]) == (True, [12])


def test_a_success_of_another_step_keeps_the_count_of_the_failing_one():
    # catches forgive without the failingStep guard: a timer firing clears the count of a failing event
    broken = pm.Reaction(set={"outcome": lambda state, data, **_: 1 / 0})
    failing = dataclasses.replace(DEFINITION, on_event={**DEFINITION.on_event, "returned": broken})
    store = _opened(LaneStore())
    assert not pm.on_event(failing, store, _event(12, "returned"))
    pm.fire_due(failing, store, now=pm._parse(store.record(KEY)["timers"]["remind"]["due"]))
    record = store.record(KEY)
    assert [e["command"] for e in record["outbox"]] == ["remind-borrower"]
    assert (record["stepFailures"], record["failingStep"]) == (1, "event:12")


DRIVER = r'''
import json
from shared import pm_engine, workers

definition = workers.PROCESS_MANAGERS[0]
store = workers.InstanceStore(definition.name)
G = pm_engine.CommitGuard
KEY = "lanes"


def cmd(i):
    return {"id": f"c{i}", "command": "x", "type": "x", "data": {}}


def row():
    return store.rows.find_one({"_id": KEY})


out = {}
base = {**pm_engine.new_record(definition, KEY), "position": 10,
        "timers": {"t": {"armingId": "a1", "due": "2030-01-01T00:00:00.000Z"}}}
out["created"] = store.commit(base, [cmd(1), cmd(2)], G("event", 10))
out["fails"] = [store.fail(KEY, "c1"), store.fail(KEY, "c1"), store.fail(KEY, "gone")]
out["sent"] = [store.sent(KEY, "c1"), store.sent(KEY, "c1")]
out["after_sent"] = [[e["id"] for e in row()["outbox"]], row().get("failures")]
out["halts"] = [store.halt(KEY, {"error": "x"}), store.halt(KEY, {"error": "y"})]
out["fail_halted"] = store.fail(KEY, "c2")
out["steps_on_halted"] = [store.commit({**base, "position": 11}, [cmd(3)], G("event", 11)),
                          store.commit(base, [cmd(4)], G("timer", 10, "t", "a1"))]
store.mark_parked(KEY)
out["held"] = [row()["position"], [e["id"] for e in row()["outbox"]], row()["halted"], row().get("parked")]
out["repairs"] = [store.repair(KEY, "c2", {}), store.repair(KEY)]
out["repaired"] = {k: row().get(k) for k in ("halted", "outbox", "timers", "nextDue", "parked", "failures")}
store.unmark_parked(KEY)
out["unmarked"] = "parked" in row()
store.strike({**store.load(KEY), "stepFailures": 1, "failingStep": "event:5"})
store.forgive(KEY, "event:6")
out["other_forgiven"] = row().get("stepFailures")
store.forgive(KEY, "event:5")
out["forgiven"] = "stepFailures" in row()
store.rows.update_one({"_id": KEY}, {"$set": {"halted": False}})
out["legacy"] = [store.commit({**base, "position": 12}, [], G("event", 12)), row()["halted"]]
print(json.dumps(out))
'''

STORES = [pytest.param(DjangoEventSourcingAdapter, marks=support.needs_pg, id="python"),
          pytest.param(DjangoEventSourcingDbAdapter, marks=support.needs_esdb, id="python-esdb")]


@pytest.mark.parametrize("adapter", STORES)
def test_the_instance_store_writes_each_lane_as_one_field_update(tmp_path, adapter):
    # catches a store lane write that replaces the record, a step on a halted instance, an
    # unguarded forgive, and a repair that leaves the dropped arming's due time behind
    out = run_app_driver(tmp_path, adapter, DRIVER)
    assert out["created"] is True
    assert out["fails"] == [1, 2, None]
    assert out["sent"] == [True, False]
    assert out["after_sent"] == [["c2"], None]
    assert out["halts"] == [True, False]
    assert out["fail_halted"] is None
    assert out["steps_on_halted"] == [False, False]
    assert out["held"] == [10, ["c2"], {"error": "x"}, True]
    assert out["repairs"] == [True, False]
    assert out["repaired"] == {"halted": None, "outbox": [], "timers": {}, "nextDue": None, "parked": True,
                               "failures": None}
    assert out["unmarked"] is False
    assert out["other_forgiven"] == 1
    assert out["forgiven"] is False
    assert out["legacy"] == [True, False]
