"""A process-manager step that lands while dispatch has a command out (0006 §6). The worker
steps instances on its feed threads and dispatches on the engine's tick thread."""

from __future__ import annotations

import copy
import threading

from esdm2python.runtime import process_manager as engine

KEY = "L2"


class RacingStore:
    """Dispatch's own load (after `send`) lets the observer run before dispatch saves."""

    def __init__(self, step) -> None:
        self.rows = {KEY: {"_id": KEY, "state": {}, "timers": {}, "retired": False,
                           "outbox": [{"id": "c1", "command": "remind-borrower", "data": {}}]}}
        self.step = step
        self.raced = False

    def load(self, key):
        row = copy.deepcopy(self.rows.get(key))
        if not self.raced:
            self.raced = True
            self.observer = threading.Thread(target=self.step, args=(self,))
            self.observer.start()
            self.observer.join(timeout=0.3)  # without the guard the step finishes here
        return row

    def save(self, record) -> None:
        self.rows[record["_id"]] = copy.deepcopy(record)

    def with_outbox(self):
        return [copy.deepcopy(r) for r in self.rows.values() if r["outbox"]]


def _arm_overdue(lock):
    def step(store) -> None:
        with lock:
            row = copy.deepcopy(store.rows[KEY])
            row["timers"]["overdue"] = {"armingId": 1, "due": "2026-01-08T17:00:00Z"}
            store.save(row)
    return step


def _run(guarded: bool) -> dict:
    lock = threading.Lock()
    store = RacingStore(_arm_overdue(lock))
    if guarded:
        engine.dispatch({"name": "loan-watch"}, store, lambda entry: "accepted", guard=lock)
    else:
        engine.dispatch({"name": "loan-watch"}, store, lambda entry: "accepted")
    store.observer.join()
    return store.rows[KEY]


def test_an_unguarded_dispatch_overwrites_a_step_that_lands_meanwhile():
    # catches a harness that never interleaves: unguarded, the armed timer is lost
    assert _run(guarded=False)["timers"] == {}


def test_the_guarded_dispatch_keeps_the_step_and_clears_the_outbox():
    # catches dispatch removing its outbox entry from a stale copy of the instance
    row = _run(guarded=True)
    assert "overdue" in row["timers"]
    assert row["outbox"] == []


def test_a_keyed_guard_locks_per_instance():
    # catches dispatch taking a per-instance guard as if it were the lock itself
    taken = []

    class Recorder:
        def __init__(self, key):
            self.key = key

        def __enter__(self):
            taken.append(self.key)

        def __exit__(self, *exc):
            return False

    store = RacingStore(lambda store: None)
    store.raced = True
    engine.dispatch({"name": "loan-watch"}, store, lambda entry: "accepted", guard=Recorder)
    assert taken == [KEY]
