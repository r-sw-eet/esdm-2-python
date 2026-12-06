"""The worker runs over a few processes. Measured before, on the library bench: one worker
process sat at 120% CPU (one interpreter lock) while the api used eleven cores, and a reminder
waited 2.8 s (p50) after its loan opened. Now process 0 runs the process engine alone and the
others split the subscriptions; an instance's steps are locked across processes."""

from __future__ import annotations

import contextlib
import datetime as dt
import os
import re
import threading
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor

import pytest

from esdm2python.adapters.django import DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter
from esdm2python.runtime import process_manager as pm
from support import files

ADAPTERS = [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter]
WORKER = "shared/management/commands/worker.py"


def _function(source: str, name: str) -> str:
    return re.search(rf"^def {name}\(.*?(?=^\S)", source, re.S | re.M).group(0)


class _Sub:
    def __init__(self, sid: str) -> None:
        self.id = sid

    def __repr__(self) -> str:
        return self.id


def _split(adapter, subscriptions: list, ticks: list) -> dict:
    worker = files(adapter, "library")[WORKER]
    scope: dict = {"SUBSCRIPTIONS": subscriptions, "TICKS": ticks, "os": os}
    for name in ("worker_processes", "_engine_feeds", "_others", "part_of"):
        exec(_function(worker, name), scope)
    return scope


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_worker_splits_every_subscription_once_and_runs_the_engine_with_its_feeds(adapter):
    # catches one process for everything, a subscription run by two processes or by none, or a
    # process manager's feed away from its engine (its commits must re-arm the engine's wake)
    subs = [_Sub(f"s{i}") for i in range(9)] + [_Sub("pm_a_1"), _Sub("pm_b_1")]
    scope = _split(adapter, subs, ["tick"])
    for parts in (2, 3, 4):
        split = [scope["part_of"](part, parts) for part in range(parts)]
        assert split[0] == ([subs[9], subs[10]], ["tick"])
        assert sorted(s.id for p in split for s in p[0]) == sorted(s.id for s in subs)
        assert all(p[1] == [] for p in split[1:])
    assert scope["part_of"](0, 1) == (subs, ["tick"])
    subs = [_Sub(f"s{i}") for i in range(11)]
    untimed = _split(adapter, subs, [])
    split = [untimed["part_of"](part, 3) for part in range(3)]
    assert all(p[0] for p in split) and sorted(s.id for p in split for s in p[0]) == sorted(s.id for s in subs)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_worker_uses_more_than_one_process_by_default(adapter, monkeypatch):
    # catches a default that keeps the whole worker on one interpreter lock
    monkeypatch.delenv("WORKER_PROCESSES", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 16)
    assert _split(adapter, [_Sub(f"s{i}") for i in range(11)], ["tick"])["worker_processes"]() == 6
    assert _split(adapter, [_Sub("s")], ["tick"])["worker_processes"]() == 2
    monkeypatch.setenv("WORKER_PROCESSES", "1")
    assert _split(adapter, [_Sub("s")], ["tick"])["worker_processes"]() == 1
    worker = files(adapter, "library")[WORKER]
    assert '"worker", f"--part={i}", f"--parts={parts}"' in worker and "os._exit(1)" in worker


class _Store(pm.RecordWrites):
    def __init__(self, n: int) -> None:
        now = dt.datetime.now(dt.timezone.utc)
        self.records = {f"k{i}": {"_id": f"k{i}", "retired": False, "retiredAt": None, "position": 0, "state": {},
                                  "outbox": [], "timers": {"remind": {"armingId": f"a{i}", "due": (now - dt.timedelta(seconds=1)).isoformat()}}}
                        for i in range(n)}
        self.busy, self.most, self.lock = 0, 0, threading.Lock()

    def due(self, now):
        return [dict(r, timers=dict(r["timers"])) for r in self.records.values() if r["timers"]]

    def load(self, key):
        with self.lock:
            self.busy += 1
            self.most = max(self.most, self.busy)
        threading.Event().wait(0.02)
        with self.lock:
            self.busy -= 1
        record = self.records[key]
        return dict(record, timers=dict(record["timers"]))

    def save(self, record):
        self.records[record["_id"]] = record


def test_due_timers_fire_side_by_side_and_the_round_reports_work():
    # catches a tick that fires one instance at a time, and one that sleeps its full pause after work
    definition = pm.Definition("watch", "id", {}, [], [], {}, {}, {}, [])
    store = _Store(12)
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert pm.fire_due(definition, store, pool=pool) is True
    assert store.most > 1
    assert all(not r["timers"] for r in store.records.values())
    assert pm.fire_due(definition, store) is False
    assert pm.dispatch(definition, type("S", (), {"with_outbox": lambda self: []})(), lambda e: "accepted") is False


class _Taken(Exception):
    """pymongo's DuplicateKeyError, for a test without pymongo."""


class _Leases:
    """The `pm_locks` collection as two processes see it: one dict, the upsert rule of MongoDB."""

    def __init__(self) -> None:
        self.rows: dict = {}
        self.lock = threading.Lock()

    def update_one(self, query, update, upsert=False):
        with self.lock:
            row = self.rows.get(query["_id"])
            if row is not None and row["until"] < query["until"]["$lt"]:
                row.update(update["$set"])
            elif row is None and upsert:
                self.rows[query["_id"]] = dict(update["$set"])
            else:
                raise _Taken("held")

    def delete_one(self, query):
        with self.lock:
            if self.rows.get(query["_id"], {}).get("token") == query["token"]:
                del self.rows[query["_id"]]


def _process_lock(leases: _Leases, adapter=DjangoEventSourcingAdapter):
    # one worker process's instance_lock: its own threading stripes, the shared lease rows
    workers = files(adapter, "library")["shared/workers.py"]
    source = re.search(r"^@contextlib.contextmanager\ndef instance_lock\(.*?(?=^\S)", workers, re.S | re.M).group(0)
    scope = {"contextlib": contextlib, "time": time, "uuid": uuid, "zlib": zlib, "threading": threading,
             "DuplicateKeyError": _Taken, "LEASE": 30.0,
             "_LOCKS": [threading.Lock() for _ in range(256)], "get_db": lambda: {"pm_locks": leases}}
    exec(source, scope)
    return scope["instance_lock"]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_instance_lock_holds_across_processes(adapter):
    # catches an in-process lock only: a tick in one process and a feed step in another interleave
    leases = _Leases()
    first, second = _process_lock(leases, adapter), _process_lock(leases, adapter)
    inside, most, guard = [0], [0], threading.Lock()

    def step(lock):
        for _ in range(20):
            with lock("watch:k1"):
                with guard:
                    inside[0] += 1
                    most[0] = max(most[0], inside[0])
                threading.Event().wait(0.001)
                with guard:
                    inside[0] -= 1

    threads = [threading.Thread(target=step, args=(lock,)) for lock in (first, second, first, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert most[0] == 1
    assert leases.rows == {}


def test_a_lease_left_by_a_dead_process_expires():
    # catches a crashed holder that blocks its instance for good
    leases = _Leases()
    leases.rows["watch:k2"] = {"until": 0.0, "token": "dead"}
    with _process_lock(leases)("watch:k2"):
        assert leases.rows["watch:k2"]["token"] != "dead"


def test_esdb_store_calls_reuse_the_threads_loop_and_connection():
    # catches asyncio.run with a new client per store call: 13.7 ms per process-manager command
    # in the worker before, 2.3 ms after (measured on the library bench stack)
    store = files(DjangoEventSourcingDbAdapter, "library")["shared/store.py"]
    assert "asyncio.run(" not in store
    assert "_LOCAL = threading.local()" in store and "@atexit.register" in store
    assert store.count("return _run(_") + store.count("    _run(_") >= 5
