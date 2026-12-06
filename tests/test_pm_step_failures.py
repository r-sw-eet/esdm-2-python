"""A process step counts only its own failures (blueprint section 3, step_failures): the count of
a failing event or timer step is `stepFailures` beside `failingStep` (`event:<id>` or
`timer:<name>:<armingId>`); a failure of a different step starts again at one, a step that goes
through clears both, and DETERMINISTIC_ATTEMPTS failures of one step halt the instance. The
outbox count (`failures`) is separate: only its own command's success clears it."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from esdm2python.model import create_model, load_directory
from esdm2python.runtime import process_manager as engine
from support import definitions_of
from support_c import MemStore

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


NOW = dt.datetime(2026, 1, 31, 12, tzinfo=dt.timezone.utc)


@pytest.fixture(scope="module")
def definition():
    model = create_model(load_directory(EXAMPLES / "trials" / "model"))
    return definitions_of(model)[0]


def _failing(definition, times: int, on: tuple[str, str] = ("on_event", "subscribed"), error=TypeError):
    """The definition with one step that raises its first `times` runs."""
    import dataclasses

    table, name = on
    reaction = getattr(definition, table)[name]
    runs = []

    def outcome(state, event, now=None, today=None):
        runs.append(1)
        if len(runs) <= times:
            raise error("unsupported operand")
        return "subscribed"

    failing = dataclasses.replace(reaction, set={**(reaction.set or {}), "outcome": outcome})
    return dataclasses.replace(definition, **{table: {**getattr(definition, table), name: failing}})


def _event(position: int, name: str, key: str, **data) -> dict:
    return {"id": str(position), "position": position, "name": name, "data": {"id": key, **data}, "time": NOW}


def _started(definition: dict, store: MemStore, key: str) -> None:
    engine.on_event(definition, store, _event(1, "trial-started", key, plan="pro", paid=True))


def test_a_process_step_counts_only_its_own_failures_a_different_step_starts_again_at_one(definition):
    # catches a count shared by every step (or by the outbox): two failures of a timer step and one
    # of the event step made three, and the event halted on failures that were not its own
    store = MemStore()
    _started(definition, store, "A")
    store.save({**store.load("A"), "stepFailures": 2, "failingStep": "timer:trial-end:a1", "failures": 2,
                "outbox": [{"id": "c1", "command": "move-to-free-plan", "type": "t", "data": {}}]})
    failing = _failing(definition, times=2)
    assert engine.on_event(failing, store, _event(3, "subscribed", "A")) is False
    record = store.record("A")
    assert (record["stepFailures"], record["failingStep"]) == (1, "event:3")
    assert record["halted"] is None
    assert engine.on_event(failing, store, _event(3, "subscribed", "A")) is False
    assert store.record("A")["stepFailures"] == 2 and store.record("A")["halted"] is None
    assert engine.on_event(failing, store, _event(3, "subscribed", "A")) is True
    record = store.record("A")
    assert record["halted"] is None and record["state"]["outcome"] == "subscribed"
    assert "stepFailures" not in record and "failingStep" not in record
    assert record["failures"] == 2  # the head command's count: only its own success clears it


def test_three_failures_of_one_timer_step_halt_naming_the_timer(definition):
    # catches a timer halt that names no event (an operator cannot tell what to skip) or that
    # counts the timer's failures together with the event steps
    store = MemStore()
    _started(definition, store, "A")
    arming = store.record("A")["timers"]["trial-end"]["armingId"]
    failing = _failing(definition, times=5, on=("on_timer", "trial-end"))
    later = NOW + dt.timedelta(days=400)
    for count in (1, 2):
        engine.fire_due(failing, store, later)
        assert store.record("A")["stepFailures"] == count and store.record("A")["halted"] is None
    engine.fire_due(failing, store, later)
    halted = store.record("A")["halted"]
    assert halted["event"] == {"id": arming, "type": "timer:trial-end"} and halted["command"] is None
    assert halted["attempts"] == 3
    assert engine.retry_instance(store, "A")["event"]["id"] == arming
    assert "stepFailures" not in store.record("A") and "failingStep" not in store.record("A")


def test_a_command_success_clears_its_count_and_a_failed_command_counts_on_the_instance(definition):
    # catches the outbox count kept on the entry (`strikes`, not in the family document) or cleared
    # by a later event step instead of by the command's own success
    store = MemStore()
    _started(definition, store, "A")
    store.save({**store.load("A"), "outbox": [{"id": "c2", "command": "move-to-free-plan", "type": "t", "data": {}}]})
    attempts = []

    def send(entry):
        attempts.append(entry["id"])
        if len(attempts) == 1:
            raise RuntimeError("refused by the command itself")
        return "accepted"

    clock = iter(range(0, 10_000, 100)).__next__
    engine.dispatch(definition, store, send, clock=clock)
    record = store.record("A")
    assert record["failures"] == 1 and all("strikes" not in e for e in record["outbox"])
    engine.on_event(definition, store, _event(4, "moved-to-free-plan", "A"))
    assert store.record("A")["failures"] == 1
    engine.dispatch(definition, store, send, clock=clock)
    assert "failures" not in store.record("A") and store.record("A")["outbox"] == []


class Crash(BaseException):
    """No Exception: what an Error is in Java or a panic in Rust."""


def test_r6_4_a_step_that_throws_a_base_exception_counts_on_the_instance_and_halts_it(definition):
    # catches a step guard that counts only Exception: the crash left the step uncounted on the
    # instance and was counted on the subscription instead, unlike the other generators
    store = MemStore()
    _started(definition, store, "A")
    failing = _failing(definition, times=3, error=Crash)
    for attempt in (1, 2):
        assert engine.on_event(failing, store, _event(3, "subscribed", "A")) is False
        record = store.record("A")
        assert (record["stepFailures"], record["failingStep"], record["halted"]) == (attempt, "event:3", None)
    assert engine.on_event(failing, store, _event(3, "subscribed", "A")) is True
    assert store.record("A")["halted"]["error"].startswith("Crash:")


@pytest.mark.parametrize("signal", [KeyboardInterrupt, SystemExit])
def test_r6_4_a_stop_signal_in_a_step_passes_to_the_lane_uncounted(definition, signal):
    # catches a step guard that counts a stop on the instance: the lane decides (shutdown or a stray, transient stop)
    store = MemStore()
    _started(definition, store, "A")
    with pytest.raises(signal):
        engine.on_event(_failing(definition, times=1, error=signal), store, _event(3, "subscribed", "A"))
    assert "stepFailures" not in store.record("A")
