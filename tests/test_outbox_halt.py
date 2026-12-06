"""A process manager's outbox: one instance's commands go out strictly in order, a transient
failure waits and neither counts nor clears the count, the third real failure halts the
instance on that command (critical log, `haltedProcesses`), and the count is stored with the
entry, so a restart in between neither forgets nor repeats it. Each test names the wrong
implementation it catches."""

from __future__ import annotations

import contextlib
import logging

import pytest

from esdm2python.runtime import process_manager as pm_engine
from esdm2python.runtime import subscriptions as rule
from support_c import MemStore

DEFINITION = pm_engine.Definition("loan-watch", "id", {}, [], [], {}, {}, {}, [])


class _Lost(Exception):
    error_code = "CONCURRENCY_CONFLICT"


def _store(*commands: str, key: str = "L1", store: MemStore | None = None) -> MemStore:
    store = store or MemStore()
    record = pm_engine.new_record(
        pm_engine.Definition("loan-watch", "id", {}, [], [], {}, {}, {}, []), key)
    record["outbox"] = [{"id": f"{key}:{c}", "command": c, "data": {}} for c in commands]
    store.save(record)
    return store


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _sender(script: dict):
    """`script`: command -> the outcomes of its sends, in order; "accepted" once they run out."""
    sent: list[str] = []

    def send(entry):
        sent.append(entry["command"])
        outcome = next(script[entry["command"]], "accepted") if entry["command"] in script else "accepted"
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return send, sent


def _restart() -> None:
    """What a new worker process starts with: none of the engine's in-memory state."""
    for name in ("_WAIT", "_TRIES", "_RETRY"):  # _RETRY: the older engine's memory
        getattr(pm_engine, name, {}).clear()


@pytest.fixture(autouse=True)
def _fresh():
    _restart()
    yield
    _restart()


def _round(store, send, clock, **more) -> None:
    pm_engine.dispatch(DEFINITION, store, send, clock=clock, transient=rule.is_transient, **more)
    clock.now += 60


def test_a_command_that_waits_holds_back_the_commands_behind_it():
    # catches a dispatch that goes on to the next command: hold-copy before charge-fine
    store, clock = _store("charge-fine", "hold-copy", "shelve-copy"), Clock()
    send, sent = _sender({"charge-fine": iter([_Lost(), _Lost()])})
    _round(store, send, clock)
    _round(store, send, clock)
    assert sent == ["charge-fine", "charge-fine"]
    assert [e["command"] for e in store.record("L1")["outbox"]] == ["charge-fine", "hold-copy", "shelve-copy"]
    _round(store, send, clock)
    assert sent == ["charge-fine", "charge-fine", "charge-fine", "hold-copy", "shelve-copy"]
    assert store.record("L1")["outbox"] == [] and not store.record("L1")["halted"]


def test_the_third_real_failure_halts_the_instance_on_its_command(caplog):
    # catches an outbox that retries a bug forever, or a halt that does not name its command
    store, clock = _store("charge-fine", "hold-copy"), Clock()
    send, sent = _sender({"charge-fine": iter([RuntimeError("no such column")] * 9)})
    with caplog.at_level(logging.CRITICAL):
        for _ in range(5):
            _round(store, send, clock)
    assert sent == ["charge-fine"] * 3  # three tries, then nothing more of this instance
    row = store.record("L1")
    halted = row["halted"]
    assert halted["command"] == {"id": "L1:charge-fine", "type": "charge-fine"} and halted["event"] is None
    assert halted["error"] == "charge-fine (L1:charge-fine) not sent: RuntimeError: no such column"
    assert halted["attempts"] == 3 and halted["since"]
    assert [e["command"] for e in row["outbox"]] == ["charge-fine", "hold-copy"]  # kept, in order
    assert pm_engine.pending(row) is False and pm_engine.next_due(row) is None
    assert [r for r in caplog.records if r.levelno == logging.CRITICAL]


def test_the_count_is_stored_with_the_entry_and_survives_a_restart():
    # catches a strike count kept in the worker's memory (or rolled back with the step's
    # transaction): every restart started over, and the instance never halted
    store, clock = _store("charge-fine"), Clock()
    send, sent = _sender({"charge-fine": iter([RuntimeError("bug")] * 9)})
    for _ in range(2):
        _round(store, send, clock)
        _restart()
        assert not store.record("L1")["halted"]
    _round(store, send, clock)
    assert len(sent) == 3 and store.record("L1")["halted"]["attempts"] == 3
    _restart()
    _round(store, send, clock)
    assert len(sent) == 3  # halted for good: a restart sends nothing more


def test_a_transient_failure_neither_counts_nor_clears_the_count():
    # catches a count that a lost race resets (never halts) or raises (halts on a store restart)
    store, clock = _store("charge-fine"), Clock()
    send, sent = _sender({"charge-fine": iter([RuntimeError("bug"), _Lost(), RuntimeError("bug"), _Lost(), _Lost(),
                                               ConnectionRefusedError(111, "refused"), RuntimeError("bug")])})
    for _ in range(6):
        _round(store, send, clock)
        assert not store.record("L1")["halted"]
    _round(store, send, clock)
    assert len(sent) == 7 and store.record("L1")["halted"]


def test_only_the_failing_instance_halts():
    # catches a halt of the whole manager for one instance's command
    store, clock = _store("charge-fine"), Clock()
    _store("hold-copy", key="L2", store=store)
    send, sent = _sender({"charge-fine": iter([KeyError("readerId")] * 3)})
    for _ in range(3):
        _round(store, send, clock)
    assert store.record("L1")["halted"] and not store.record("L2")["halted"]
    assert store.record("L2")["outbox"] == [] and sent.count("hold-copy") == 1


def test_an_atomic_dispatch_sends_inside_the_step_and_skips_what_already_left():
    # catches a send outside the guard that takes the command out of the outbox
    store, clock, held = _store("charge-fine"), Clock(), []

    @contextlib.contextmanager
    def guard(key):
        held.append(key)
        try:
            yield
        finally:
            held.pop()

    seen = []

    def send(entry):
        seen.append((entry["command"], list(held)))
        return "accepted"

    stale = store.with_outbox()  # read before another round sent the command
    _round(store, send, clock, guard=guard, atomic=True)
    assert seen == [("charge-fine", ["L1"])] and store.record("L1")["outbox"] == []
    assert pm_engine._send_all(DEFINITION, store, send, guard, clock, rule.is_transient, True, stale[0]) is False
    assert len(seen) == 1  # the entry had left the outbox: not sent again


def test_halted_instances_list_the_halt_as_health_shows_it():
    # catches a halt that only the log knows about, or an entry without its command as {id, type}
    store, clock = _store("charge-fine"), Clock()
    send, _ = _sender({"charge-fine": iter([KeyError("x")] * 3)})
    for _ in range(3):
        _round(store, send, clock)
    entries = pm_engine.halted_instances(DEFINITION, store)
    assert len(entries) == 1
    entry = entries[0]
    assert {k: entry[k] for k in ("id", "instance", "command", "attempts")} == {
        "id": "pm_loan_watch_1", "instance": "L1", "command": {"id": "L1:charge-fine", "type": "charge-fine"},
        "attempts": 3}
    assert "event" not in entry
    assert entry["error"].startswith("charge-fine (L1:charge-fine) not sent: KeyError")
    body = rule.health(["pm_loan_watch_1"], [], {"eventStore": "OK"}, processes=entries)
    assert body["status"]["processes"] == "HALTED" and body["status"]["subscriptions"] == "OK"
    assert body["haltedProcesses"] == entries
    quiet = rule.health(["pm_loan_watch_1"], [], {"eventStore": "OK"})
    assert quiet["status"]["processes"] == "OK" and quiet["haltedProcesses"] == []


def test_an_older_halt_reads_in_the_new_shape():
    # catches a stored `halted: "<text>"` of an older app that health could no longer read
    record = {"_id": "L1", "halted": "boom", "outbox": [{"id": "c1", "command": "charge-fine", "data": {}}]}
    entry = pm_engine.halted_entry(record)
    assert entry["command"] == {"id": "c1", "type": "charge-fine"} and entry["error"] == "boom"
    assert pm_engine.halted_entry({"halted": None}) is None


class _Crash(BaseException):
    """No Exception: what an Error is in Java or a panic in Rust."""


def test_r6_6_a_send_that_throws_a_base_exception_counts_on_the_instance_and_halts_it():
    # catches a dispatch that counts only Exception: the crash escaped to the worker, uncounted
    store, clock = _store("charge-fine", "hold-copy"), Clock()
    sent: list[str] = []

    def send(entry):
        sent.append(entry["command"])
        raise _Crash("segfault in the driver")

    for _ in range(5):
        _round(store, send, clock)
    assert sent == ["charge-fine"] * 3
    halted = store.record("L1")["halted"]
    assert halted["error"] == "charge-fine (L1:charge-fine) not sent: _Crash: segfault in the driver"
    assert [e["command"] for e in store.record("L1")["outbox"]] == ["charge-fine", "hold-copy"]


@pytest.mark.parametrize("signal", [KeyboardInterrupt, SystemExit])
def test_r6_6_a_stop_signal_in_a_send_passes_to_the_lane_uncounted(signal):
    # catches a dispatch that counts a stop on the instance: the lane decides (shutdown or a stray stop)
    store, clock = _store("charge-fine"), Clock()

    def send(entry):
        raise signal()

    with pytest.raises(signal):
        _round(store, send, clock)
    row = store.record("L1")
    assert not row["halted"] and "failures" not in row["outbox"][0] and not row.get("failures")
