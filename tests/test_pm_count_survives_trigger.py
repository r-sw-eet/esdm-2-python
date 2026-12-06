"""An event applied to a process-manager instance never resets the strikes of a command still
failing in its outbox: only that command's own success (or `ops retry-instance`) does."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from esdm2python.model import create_model, load_directory
from esdm2python.runtime import process_manager as pm_engine
from esdm2python.runtime import subscriptions as rule
from support import definitions_of
from support_c import MemStore

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


NOW = dt.datetime(2026, 1, 31, 12, tzinfo=dt.timezone.utc)


class _Refused(Exception):
    error_code = "INVALID_ID"  # a refusal of the command itself: an attempt (D12)


def _definition() -> dict:
    model = create_model(load_directory(EXAMPLES / "trials" / "model"))
    return definitions_of(model)[0]


def test_a_later_event_of_the_instance_keeps_the_strikes_of_its_failing_command():
    # catches a trigger that clears the count, so the command is sent a fourth time
    definition, store = _definition(), MemStore()
    pm_engine.on_event(definition, store, {"position": 1, "name": "trial-started", "time": NOW,
                                           "data": {"id": "T1", "plan": "pro", "paid": True}})
    record = store.load("T1")
    record["outbox"] = [{"id": "T1:x", "command": "move-to-free-plan", "data": {"id": "T1"}}]
    store.save(record)
    sent: list[str] = []
    clock = [100.0]

    def send(entry):
        sent.append(entry["id"])
        raise _Refused("no such trial")

    def round_() -> None:
        pm_engine.dispatch(definition, store, send, clock=lambda: clock[0], transient=rule.is_transient)
        clock[0] += 60

    round_()
    round_()
    pm_engine.on_event(definition, store, {"position": 2, "name": "subscribed", "time": NOW,
                                           "data": {"id": "T1", "plan": "pro"}})
    assert store.load("T1")["position"] == 2  # the later event was applied, not parked
    for _ in range(3):
        round_()
    assert sent == ["T1:x"] * 3
    assert pm_engine.halted_entry(store.load("T1"))["command"]["id"] == "T1:x"
