"""A process-manager step commit writes only its own fields in one guarded update (blueprint
R6-1): an event step lands on an instance behind the event's position, a timer step on the
position it was computed from; the outbox only grows by the step's commands, and the fields of
the dispatch, halt and inbox lanes stay as those lanes left them. A whole-record save from a
step read before another lane wrote drops a queued command, resends a sent one or un-halts."""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

import support
from esdm2python.adapters.django import DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter
from esdm2python.runtime import process_manager as pm
from support_c import MemStore, run_app_driver

KEY = "L1"
OPENED = {"id": "10", "position": 10, "name": "opened", "data": {"id": KEY},
          "time": dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)}


def _event(position: int, name: str) -> dict:
    return {**OPENED, "id": str(position), "position": position, "name": name}


DEFINITION = pm.Definition(
    "loan", "id", {"id": None, "outcome": None}, ["opened"], ["opened", "overdue", "returned"],
    {"remind": {"value": 1, "unit": "day"}},
    {"opened": pm.Reaction(arm=("remind",)),
     "overdue": pm.Reaction(emits=("charge-fine",), emit={"charge-fine": lambda state, data, **_: {"id": state["id"]}}),
     "returned": pm.Reaction(set={"outcome": lambda state, data, **_: "returned"}, cancel=("remind",))},
    {"remind": pm.Reaction(emits=("remind-borrower",),
                           emit={"remind-borrower": lambda state, data, **_: {"id": state["id"]}})},
    [])


class RacingStore(MemStore):
    """The next load hands out the record as it was, then lets another lane write before the
    step that loaded it commits: the window two workers share once a lease ran out."""

    def __init__(self) -> None:
        super().__init__()
        self.meanwhile = None

    def load(self, key: str) -> dict | None:
        row = super().load(key)
        other, self.meanwhile = self.meanwhile, None
        if other is not None:
            other(self)
        return row


def _opened() -> RacingStore:
    store = RacingStore()
    assert pm.on_event(DEFINITION, store, OPENED)
    return store


def test_a_stale_event_step_keeps_the_command_a_concurrent_step_queued():
    # catches a feed step that saves the whole record it read: the command queued meanwhile is lost
    store = _opened()
    store.meanwhile = lambda s: pm.on_event(DEFINITION, s, _event(11, "overdue"))
    assert pm.on_event(DEFINITION, store, _event(12, "returned"))
    record = store.record(KEY)
    assert [e["id"] for e in record["outbox"]] == [f"loan:{KEY}:11:0"]
    assert (record["position"], record["state"]["outcome"]) == (12, "returned")


def test_a_stale_event_step_does_not_resend_a_command_dispatch_took_out():
    # catches a feed step that writes back the outbox it read after dispatch pulled a sent command
    store = _opened()
    assert pm.on_event(DEFINITION, store, _event(11, "overdue"))

    def sent(s: RacingStore) -> None:
        s.save({**s.record(KEY), "outbox": []})

    store.meanwhile = sent
    assert pm.on_event(DEFINITION, store, _event(12, "returned"))
    assert store.record(KEY)["outbox"] == []


def test_a_stale_event_step_does_not_unhalt_the_instance():
    # catches a feed step that writes `halted` from the copy it read before the halt landed
    store = _opened()

    def halt(s: RacingStore) -> None:
        s.save({**s.record(KEY), "halted": {"command": None, "event": None, "error": "x", "attempts": 3,
                                            "since": "2026-01-01T00:00:00.000Z"}})

    store.meanwhile = halt
    assert pm.on_event(DEFINITION, store, _event(12, "returned"))
    assert store.record(KEY)["halted"]


def test_a_stale_timer_step_fires_nothing_once_an_event_moved_the_instance():
    # catches a timer step that saves its stale view over the event step that landed meanwhile
    store = _opened()
    due = pm._parse(store.record(KEY)["timers"]["remind"]["due"]) + dt.timedelta(seconds=1)
    fire_loads = []

    def event_lands(s: RacingStore) -> None:
        pm.on_event(DEFINITION, s, _event(12, "returned"))

    original = store.load

    def load(key: str):
        fire_loads.append(key)
        if len(fire_loads) == 1:  # the firing's own read of the instance
            store.meanwhile = event_lands
        return original(key)

    store.load = load
    pm.fire_due(DEFINITION, store, now=due)
    record = store.record(KEY)
    assert (record["position"], record["state"]["outcome"], record["outbox"]) == (12, "returned", [])


def test_a_failed_step_writes_only_its_count_and_a_success_clears_it():
    # catches the failure handler writing the whole record, and a commit that keeps a stale count
    store = _opened()
    broken = pm.Reaction(set={"outcome": lambda state, data, **_: 1 / 0})
    failing = dataclasses.replace(DEFINITION, on_event={**DEFINITION.on_event, "returned": broken})
    store.meanwhile = lambda s: s.save({**s.record(KEY), "outbox": [{"id": "q", "command": "c", "data": {}}]})
    assert not pm.on_event(failing, store, _event(12, "returned"))
    record = store.record(KEY)
    assert (record["stepFailures"], record["outbox"][0]["id"], record["position"]) == (1, "q", 10)
    assert pm.on_event(DEFINITION, store, _event(12, "returned"))
    assert "stepFailures" not in store.record(KEY) and store.record(KEY)["outbox"][0]["id"] == "q"


DRIVER = r'''
import json
from shared import pm_engine, workers

definition = workers.PROCESS_MANAGERS[0]
store = workers.InstanceStore(definition.name)
G = pm_engine.CommitGuard
KEY = "race"


def cmd(i):
    return {"id": f"c{i}", "command": "x", "type": "x", "data": {}}


def ids():
    return [e["id"] for e in store.load(KEY)["outbox"]]


out = {}
base = {**pm_engine.new_record(definition, KEY), "position": 10}
out["created"] = store.commit(base, [], G("event", 10))
stale = store.load(KEY)
out["queued"] = store.commit({**stale, "position": 11}, [cmd(1)], G("event", 11))
out["stale"] = store.commit({**stale, "position": 12, "state": {**stale["state"], "seen": 1}}, [], G("event", 12))
out["kept"] = ids()
stale = store.load(KEY)
store.rows.update_one({"_id": KEY}, {"$pull": {"outbox": {"id": "c1"}}})
store.rows.update_one({"_id": KEY}, {"$set": {"failures": 2, "parked": True}})
out["after_flush"] = store.commit({**stale, "position": 13}, [], G("event", 13))
row = store.rows.find_one({"_id": KEY})
out["flushed"] = [e["id"] for e in row["outbox"]]
out["others"] = [row.get("halted"), row.get("failures"), row.get("parked")]
store.rows.update_one({"_id": KEY}, {"$set": {"halted": {"error": "x"}}})
out["on_halted"] = store.commit({**stale, "position": 14}, [cmd(8)], G("event", 14))
out["replay"] = store.commit({**stale, "position": 13}, [cmd(7)], G("event", 13))
out["timer_stale"] = store.commit(stale, [cmd(9)], G("timer", 12, "remind", "a1"))
out["position"] = store.load(KEY)["position"]
out["outbox"] = ids()
first = {**pm_engine.new_record(definition, "new"), "stepFailures": 1, "failingStep": "event:5"}
store.strike(first)
row = store.rows.find_one({"_id": "new"})
out["struck"] = {k: v for k, v in row.items() if k in ("stepFailures", "position", "outbox")}
store.forgive("new", "event:5")
out["forgiven"] = "stepFailures" in store.rows.find_one({"_id": "new"})
print(json.dumps(out))
'''

STORES = [pytest.param(DjangoEventSourcingAdapter, marks=support.needs_pg, id="python"),
          pytest.param(DjangoEventSourcingDbAdapter, marks=support.needs_esdb, id="python-esdb")]


@pytest.mark.parametrize("adapter", STORES)
def test_the_instance_store_commits_a_step_as_one_guarded_field_update(tmp_path, adapter):
    # catches a store that replaces the record, upserts over a newer row, or lets a stale timer
    # or any step on a halted instance land
    result = run_app_driver(tmp_path, adapter, DRIVER)
    assert [result["created"], result["queued"], result["stale"], result["kept"]] == [True, True, True, ["c1"]]
    assert [result["after_flush"], result["flushed"]] == [True, []]
    assert result["others"] == [None, 2, True]
    assert result["on_halted"] is False
    assert [result["replay"], result["timer_stale"], result["position"], result["outbox"]] == [False, False, 13, []]
    assert result["struck"] == {"stepFailures": 1, "position": -1, "outbox": []}
    assert result["forgiven"] is False


NO_POSITION_DRIVER = r'''
import json
from shared import pm_engine, workers

R = pm_engine.Reaction
definition = pm_engine.Definition(
    "loan", "id", {"id": None}, ["opened"], ["opened"], {"remind": {"value": 1, "unit": "day"}}, {},
    {"remind": R(emits=("remind-borrower",), emit={"remind-borrower": lambda state, data, **_: {"id": state["id"]}})},
    [])
store = workers.InstanceStore("library-loan-np")
due = "2026-01-01T00:00:00.000Z"
store.rows.insert_one({"_id": "np", "state": {"id": "np"}, "retired": False, "retiredAt": None,
                       "timers": {"remind": {"due": due, "armingId": "a1"}}, "nextDue": due, "outbox": [],
                       "halted": None})
now = pm_engine._parse("2026-01-02T00:00:00.000Z")
pm_engine.fire_due(definition, store, now=now)
pm_engine.fire_due(definition, store, now=now)
row = store.rows.find_one({"_id": "np"})
print(json.dumps({"outbox": [e["command"] for e in row["outbox"]], "timers": row["timers"]}))
'''


def _no_position_record() -> dict:
    due = "2026-01-01T00:00:00.000Z"
    record = {**pm.new_record(DEFINITION, KEY), "timers": {"remind": {"due": due, "armingId": "a1"}}}
    record.pop("position")
    return record


def test_r6_2f_the_in_memory_commit_lands_a_timer_step_on_a_record_without_position():
    # catches an in-memory guard that compares the stored position exactly (or reads a missing one)
    current = _no_position_record()
    step = {**pm.new_record(DEFINITION, KEY), "timers": {}}
    row = pm.committed(current, step, [{"id": "c1", "command": "remind-borrower", "type": "t", "data": {}}],
                       pm.CommitGuard("timer", pm.NO_POSITION, "remind", "a1"))
    assert row is not None and [e["id"] for e in row["outbox"]] == ["c1"] and row["timers"] == {}
    assert pm.committed(current, step, [], pm.CommitGuard("event", 3)) is not None


def test_r6_2f_the_timer_guard_matches_a_missing_or_null_position_as_no_position():
    # catches a stored filter `position: -1` that strands the timers of a record stored without position
    where = pm.commit_update(_no_position_record(), [], pm.CommitGuard("timer", pm.NO_POSITION, "remind", "a1"))[0]
    assert where["position"] == {"$in": [pm.NO_POSITION, None]}
    where = pm.commit_update(_no_position_record(), [], pm.CommitGuard("timer", 7, "remind", "a1"))[0]
    assert where["position"] == 7


@pytest.mark.parametrize("adapter", STORES)
def test_r6_2f_a_stored_record_without_position_fires_its_due_timer_once(tmp_path, adapter):
    # catches the live store's guard `position: -1` missing a document that has no position field
    result = run_app_driver(tmp_path, adapter, NO_POSITION_DRIVER)
    assert result == {"outbox": ["remind-borrower"], "timers": {}}
