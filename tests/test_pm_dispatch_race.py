"""A process-manager step that lands while dispatch has a command out (0006 §6). The worker
steps instances on its feed threads and dispatches on the engine's tick thread; a sent command
leaves the outbox by its own write, never a save of the record dispatch read (blueprint R5-1)."""

from __future__ import annotations

import copy
import threading

from esdm2python.runtime import process_manager as engine

KEY = "L2"


class RacingStore(engine.RecordWrites):
    """Dispatch's first touch of the store after `send` lets the observer run: a load hands out
    the row as it was before, `sent` pulls the command in one write like the document store."""

    def __init__(self, step) -> None:
        self.rows = {KEY: {"_id": KEY, "state": {}, "timers": {}, "retired": False,
                           "outbox": [{"id": "c1", "command": "remind-borrower", "data": {}}]}}
        self.step = step
        self.raced = False

    def _race(self) -> None:
        if not self.raced:
            self.raced = True
            self.observer = threading.Thread(target=self.step, args=(self,))
            self.observer.start()
            self.observer.join(timeout=0.3)  # unless a held guard blocks it, the step finishes here

    def load(self, key):
        row = copy.deepcopy(self.rows.get(key))
        self._race()
        return row

    def sent(self, key, command_id) -> bool:
        self._race()
        row = self.rows[key]
        kept = [e for e in row["outbox"] if e["id"] != command_id]
        pulled = len(kept) < len(row["outbox"])
        row["outbox"] = kept
        row.pop("failures", None)
        return pulled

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


def test_an_unguarded_dispatch_keeps_a_step_that_lands_meanwhile():
    # catches dispatch saving the record it loaded after the send: the timer armed meanwhile is lost
    row = _run(guarded=False)
    assert "overdue" in row["timers"]
    assert row["outbox"] == []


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
    engine.dispatch({"name": "loan-watch"}, store, lambda entry: "accepted", guard=Recorder, atomic=True)
    assert taken == [KEY]
