"""The emitted app's runtime around the subscriptions, the same on both event stores: the
cursor and status store (proposal 1001 M6, M7), the runner (M8), the process engine and the
outbound handlers (M11, M16), and the roles, health and repair CLI (M16).

Templates fill `__NAME__` placeholders (no `%` formatting), so their code stays plain Python.
"""

from __future__ import annotations

CURSOR = '''"""Cursors (proposal 1001 M7) and statuses (M6) of every subscription: one document per
subscription in the MongoDB collection `subscriptions`, `{_id, position, state, event_id,
event_type, error, attempts, since, last, skipped}`. The worker writes it; the api (`GET /health`) and `ops`
read it, so nothing about a subscription lives only in a process's memory."""

from __future__ import annotations

from pymongo.errors import DuplicateKeyError

from shared import store
from shared import subscriptions as rule
from shared.mongo import get_db

rule.STORES.append(store)

IDS = __IDS__
# deployed into a running system these start at the feed's end (0006 §4); a read model starts
# before the first event, since it is rebuilt from the whole log
AT_END = __AT_END__
# id -> the id an older app gave the same subscription: its cursor carries over (1001 section 4)
RENAMED = __RENAMED__


def _rows():
    return get_db()["subscriptions"]


def _status(row: dict) -> dict:
    return {**{k: v for k, v in row.items() if k != "_id"}, "id": row["_id"]}


class MongoStatuses:
    """The status store port of `shared.subscriptions.Registry`."""

    def get(self, sid: str) -> dict | None:
        row = _rows().find_one({"_id": sid})
        return None if row is None else _status(row)

    def put(self, sid: str, fields: dict, unset: list[str], over: dict) -> bool:
        update: dict = {"$set": fields}
        if unset:
            update["$unset"] = {name: "" for name in unset}
        return _rows().update_one({"_id": sid, **over}, update).matched_count == 1

    def rows(self) -> list[dict]:
        return [_status(row) for row in _rows().find({"_id": {"$in": IDS}})]

    def repair(self, sid: str, event_id, fields: dict, skipped: str | None = None) -> bool:
        """Clear the halt on `event_id` only while it still stands, with its counts; a skip names the
        event the worker passes over in the same write, and does not move the cursor."""
        update: dict = {"$set": fields, "$unset": {"failures": ""}}
        if skipped is not None:
            update["$addToSet"] = {"skipped": skipped}
        return _rows().update_one({"_id": sid, "state": "halted", "event_id": event_id}, update).matched_count == 1


REGISTRY = rule.Registry(MongoStatuses())


def load(sid: str) -> int | None:
    """The position of the last handled event; None before the first."""
    row = _rows().find_one({"_id": sid}, {"position": 1})
    return None if row is None or row.get("position") is None else int(row["position"])


def resume(sid: str) -> dict:
    """Where a feed starts: its `position`, the `last` event that proves the store is the same one, and
    the `skipped` events it passes over."""
    row = _rows().find_one({"_id": sid}) or {}
    at = row.get("position")
    return {"position": None if at is None else int(at), "last": row.get("last"), "skipped": row.get("skipped") or []}


def save(sid: str, at: int, last: dict | None = None, passed=()) -> None:
    """Move the cursor to `at`, its event with it; it never moves back. The skipped events it has passed
    are forgotten."""
    update: dict = {"$set": {"position": int(at), **({} if last is None else {"last": last})}}
    if passed:
        update["$pull"] = {"skipped": {"$in": list(passed)}}
    _rows().update_one({"_id": sid, "$or": [{"position": {"$lt": int(at)}}, {"position": None}]}, update)


def check_store(sid: str, position: int | None, last: dict | None) -> None:
    """Raises when the event store is not the one the cursor comes from (a backup older than the read
    store, another store): its new events would lie where the subscription has been, and none be handled."""
    if position is None:
        return
    newest = store.newest()
    at = -1 if newest is None else newest
    if at < position:
        raise rule.Misconfigured(f"{rule.OTHER_STORE}: {sid} is at {position}, and the newest event is "
                                 f"{'none' if newest is None else newest}")
    if last is not None and store.hash_at(int(last["id"])) != last["hash"]:
        raise rule.Misconfigured(f"{rule.OTHER_STORE}: {sid} has read another event {last['id']}")


def check_stores() -> None:
    """At boot, before any feed runs."""
    for sid in IDS:
        start = resume(sid)
        check_store(sid, start["position"], start["last"])


def carry_over(old: str, new: str) -> bool:
    """Give `new` the cursor `old` had and drop `old`. False when `old` has none."""
    row = _rows().find_one({"_id": old})
    if row is None:
        return False
    at = row.get("position")
    start = {"$setOnInsert": rule.running() | {"position": None}} if at is None else {
        "$max": {"position": int(at)}, "$setOnInsert": rule.running()}
    _rows().update_one({"_id": new}, start, upsert=True)
    _rows().delete_one({"_id": old})
    return True


def ensure() -> None:
    """Create the missing cursors before any feed starts: carried over from an older id, else
    at the feed's end for a reaction, before the first event for a read model."""
    head = None
    # an earlier release kept -1 before the first event and its counts under `failing`
    _rows().update_many({"_id": {"$in": IDS}, "position": -1}, {"$set": {"position": None}})
    _rows().update_many({"_id": {"$in": IDS}, "failing": {"$exists": True}}, {"$unset": {"failing": ""}})
    for sid in IDS:
        if _rows().find_one({"_id": sid, "position": {"$exists": True}}, {"_id": 1}) is not None:
            continue
        if sid in RENAMED and carry_over(RENAMED[sid], sid):
            continue
        if sid in AT_END:
            head = store.head() if head is None else head
        at = head if sid in AT_END else None
        try:
            _rows().update_one({"_id": sid, "position": {"$exists": False}},
                               {"$set": {"position": at}, "$setOnInsert": rule.running()},
                               upsert=True)
        except DuplicateKeyError:  # another process set it first
            pass


def started() -> bool:
    """Every subscription knows where it starts."""
    return _rows().count_documents({"_id": {"$in": IDS}, "position": {"$exists": True}}) == len(IDS)


def statuses() -> list[dict]:
    return REGISTRY.statuses_of(IDS)


def rows() -> list[dict]:
    return REGISTRY.statuses.rows()
'''

FEED = '''"""The subscription runner (proposal 1001 M8): each subscription reads the event store from its
own cursor and hands every event it takes to its handler under the failure rule; events of one
lane key in order, different keys side by side. `run` never ends on its own (1002 §10): a read
error is retried or counted like a handler error, and a halted subscription waits until
`ops retry` or `ops skip` clears its halt."""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

from shared import cursor, keyed, store
from shared import subscriptions as rule
from shared.events import Fed

log = logging.getLogger("subscriptions")
# how often a halted subscription looks whether `ops retry` or `ops skip` released it
RELEASE_POLL_MS = 1000
# events and requests in work may finish for this long when the process stops; compose.yaml gives it 15 s
STOP_DEADLINE_MS = 8000
_RUNNERS: dict[str, keyed.Runner] = {}


def reached(sid: str) -> int | None:
    """Every event up to here is handled by this process, or was before it started."""
    runner = _RUNNERS.get(sid)
    return None if runner is None else runner.reached


def stop(deadline: float) -> None:
    """With STOPPING set: nothing new starts, what runs may finish up to the deadline (a monotonic time),
    then every cursor is saved over what is done."""
    runners = list(_RUNNERS.values())
    for runner in runners:
        runner.end()
    for runner in runners:
        runner.drain(deadline)


@dataclass(frozen=True)
class Subscription:
    id: str
    types: frozenset  # the event types its handler takes; the others are passed over
    handle: Callable
    key: Callable  # the lane of an event, keyed.SKIP for one it does not touch


async def run(subscription: Subscription) -> None:
    """Run one subscription until the worker stops."""
    pool = ThreadPoolExecutor(max_workers=keyed.IN_FLIGHT, thread_name_prefix=subscription.id)
    attempt = 0
    while not rule.STOPPING.is_set():
        try:
            started = await asyncio.to_thread(cursor.REGISTRY.register, subscription.id)
            start = await asyncio.to_thread(cursor.resume, subscription.id)
        except Exception as error:  # the status store is away: wait for it like for a read
            attempt += 1
            log.warning("subscription %s: status store not reachable (%s)", subscription.id, rule.describe(error))
            await asyncio.sleep(rule.delay(attempt))
            continue
        attempt = 0
        if started:
            await _feed(subscription, pool, start)
        if not rule.STOPPING.is_set():
            await _resumed(subscription.id)
    await asyncio.Event().wait()  # the process is about to end: a feed that returned would look like one that died


def watch_standstills() -> None:
    """On a thread of its own: it waits for nothing the events it watches may hold."""
    while True:
        time.sleep(keyed.SAVE_EVERY_MS / 1000)
        try:
            cursor.REGISTRY.standstills()
        except Exception as error:
            log.warning("the look for standstills failed (%s)", rule.describe(error))


async def _resumed(sid: str) -> None:
    while True:
        try:
            if await asyncio.to_thread(cursor.REGISTRY.halted, sid) is None:
                return
        except Exception as error:
            log.warning("subscription %s: status store not reachable (%s)", sid, rule.describe(error))
        await asyncio.sleep(RELEASE_POLL_MS / 1000)


async def _feed(subscription: Subscription, pool: ThreadPoolExecutor, start: dict) -> None:
    """Read and hand on until the subscription halts or the worker stops; an end in a lane ends the read at once."""
    sid, loop, ended = subscription.id, asyncio.get_running_loop(), asyncio.Event()

    def on_end() -> None:
        cursor.REGISTRY.end(sid)
        loop.call_soon_threadsafe(ended.set)

    runner = keyed.Runner(functools.partial(cursor.save, sid), pool, start=start["position"], last=start["last"],
                          skipped=start["skipped"], on_end=on_end)
    _RUNNERS[sid] = runner
    if rule.STOPPING.is_set():
        runner.end()
    reader, over = asyncio.ensure_future(_read(subscription, runner)), asyncio.ensure_future(ended.wait())
    try:
        await asyncio.wait({reader, over}, return_when=asyncio.FIRST_COMPLETED)
        if reader.done():
            reader.result()
    finally:
        runner.end()
        for task in (reader, over):
            task.cancel()
    await asyncio.wait({reader})
    if rule.STOPPING.is_set():  # `stop` waits for the lanes
        return
    await asyncio.to_thread(runner.drain)
    if runner.broken is not None:
        raise runner.broken


async def _read(subscription: Subscription, runner: keyed.Runner) -> None:
    sid, after = subscription.id, runner.reached
    tries, failed_at = 0, None
    while True:
        try:
            await asyncio.to_thread(cursor.check_store, sid, after, runner.window.last)
            # the store yields only after a read went through: the feed is open again
            async for item in store.observe(after, subscription.types):
                if tries:
                    await asyncio.to_thread(cursor.REGISTRY.passed, sid, rule.read_after(failed_at))
                    tries = 0
                if not isinstance(item, Fed):
                    await asyncio.to_thread(cursor.REGISTRY.connected, sid)
                    continue
                if not await _take(subscription, runner, item):
                    return
                after = item.position
            raise ConnectionError("the event stream ended")
        except Exception as error:
            if runner.ended:
                return
            if not tries:
                failed_at = after
            tries += 1
            if not await asyncio.to_thread(cursor.REGISTRY.read_or_halt, sid, failed_at, error, tries):
                return


async def _skip(runner: keyed.Runner, item: Fed, size: int = 0) -> bool:
    taken = runner.skip(item.position, item.hash, size, wait=False)
    if taken is None:  # the window is full: wait for room on a thread
        taken = await asyncio.to_thread(runner.skip, item.position, item.hash, size)
    return taken


async def _take(subscription: Subscription, runner: keyed.Runner, item: Fed) -> bool:
    """Hand one event on; False once the run of the subscription ended."""
    sid, event = subscription.id, item.event
    if event is None or str(item.position) in runner.skipped:
        return await _skip(runner, item)
    if event.type not in subscription.types:
        log.debug("subscription %s passes over event %s of type %s", sid, event.id, event.type)
        return await _skip(runner, item)
    troubled = False
    try:
        at = subscription.key(event)
    except BaseException as failure:  # an undecodable event: the lane key falls under the failure rule
        if rule.stop_signal(failure):
            raise
        outcome = await asyncio.to_thread(cursor.REGISTRY.value_or_halt, sid, event.id, event.type,
                                          functools.partial(subscription.key, event), settle=False, first=failure)
        if outcome.past:
            return await _skip(runner, item, item.bytes)
        if not outcome.done:
            return False
        at, troubled = outcome.value, outcome.troubled
    if at is keyed.SKIP:
        if troubled:
            await asyncio.to_thread(cursor.REGISTRY.passed, sid, (str(event.id), event.type))
        return await _skip(runner, item, item.bytes)
    handle = functools.partial(cursor.REGISTRY.handle_or_halt, sid, event.id, event.type,
                               functools.partial(subscription.handle, event), troubled)
    taken = runner.submit(item.position, at, handle, item.hash, item.bytes, wait=False)
    if taken is None:  # IN_FLIGHT keys in work or the window full: wait for room on a thread
        taken = await asyncio.to_thread(runner.submit, item.position, at, handle, item.hash, item.bytes)
    return taken
'''

APP = '''"""The app's roles and operator surface (proposal 1001 M16): `APP_ROLE` picks what a container
runs, every role probes its stores before it starts, `GET /health` and the repair CLI `ops`
read every status from the stores."""

from __future__ import annotations

import datetime as dt
import logging
import os
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from urllib.parse import urlsplit

from shared import cursor, store
from shared import subscriptions as rule
from shared.mongo import get_db
from shared.mongo import probe as probe_readstore
__PROCESS_IMPORT__



class Role(StrEnum):
    API = "api"
    WORKER = "worker"
    ALL = "all"


ROLES = tuple(Role)
USAGE, CONFIGURATION_ERROR = 64, 78
log = logging.getLogger("boot")
# a store that takes the connection but never answers must not hold a health route past this
HEALTH_READ_DEADLINE_MS = 2000
_HEALTH_READS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="health")
HEARTBEAT = os.environ.get("OPS_HEARTBEAT", "/tmp/esdm-worker.alive")
HEARTBEAT_STALE_MS = 30_000
WORKER_BEAT_EVERY_MS = 10_000
WORKER_BEAT_STALE_MS = 60_000
UP_SINCE = time.time()


def main() -> str:
    """The role of this process; an unset or unknown APP_ROLE ends it (exit 64)."""
    role = os.environ.get("APP_ROLE", "")
    if role not in ROLES:
        print(f"APP_ROLE must be one of {', '.join(ROLES)}, not {role!r}", file=sys.stderr, flush=True)
        sys.exit(USAGE)
    return role


def _hosts() -> list[tuple[str, str]]:
    found = [("eventStore", host) for host in store.hosts()]
    mongo = urlsplit(os.environ.get("MONGO_URL", "mongodb://readstore:27017"))
    found += [("readStore", part.rsplit(":", 1)[0]) for part in (mongo.netloc.rsplit("@", 1)[-1]).split(",") if part]
    return found


# a compose network's resolver answers an unknown name with EAI_AGAIN, not EAI_NONAME: at boot
# both mean the host does not resolve (after boot a failed lookup stays transient)
_UNRESOLVED = {socket.EAI_NONAME, socket.EAI_AGAIN, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)}


def _unknown_host(host: str) -> bool:
    try:
        socket.getaddrinfo(host, None)
        return False
    except socket.gaierror as error:
        return error.errno in _UNRESOLVED


def probe_stores() -> None:
    """Every store this role uses answers a real authenticated call before the role starts
    (1002 §11). A configuration error, or a host no resolver knows, ends the process with 78;
    an unreachable store is waited for."""
    for name, host in _hosts():
        if _unknown_host(host):
            log.critical("configuration error: %s: host %r is unknown", name, host)
            sys.exit(CONFIGURATION_ERROR)
    at_boot(_prepared, "eventStore")
    at_boot(probe_readstore, "readStore")


def _prepared() -> None:
    store.prepare()
    store.probe()


def at_boot(step, name: str = "readStore") -> None:
    """A boot step under the probe rule: a configuration error ends the process with 78, an outage is
    waited out, and the third other failure ends the process with 1."""
    attempt = failures = 0
    while True:
        try:
            step()
            return
        except Exception as error:
            if rule.configuration(error):
                log.critical("configuration error: %s: %s", name, rule.describe(error))
                sys.exit(CONFIGURATION_ERROR)
            attempt += 1
            failures += rule.classify(error) != rule.TRANSIENT
            if failures >= rule.DETERMINISTIC_ATTEMPTS:
                log.critical("boot failed: %s: %s", name, rule.describe(error))
                sys.exit(1)
            log.warning("waiting for %s (%s)", name, rule.describe(error))
            time.sleep(rule.delay(attempt))


def _probe(check) -> str:
    try:
        check()
        return "OK"
    except Exception:
        return "ERROR"


def _by(future, deadline: float):
    try:
        return future.result(timeout=max(0.0, deadline - time.monotonic()))
    except BaseException:
        future.cancel()
        raise


def within(read):
    """`read()` under the health deadline; no answer in time raises TimeoutError."""
    return _by(_HEALTH_READS.submit(read), time.monotonic() + HEALTH_READ_DEADLINE_MS / 1000)


def beat() -> None:
    """The worker is alive, by the clock of the read store: the api may run on another machine."""
    get_db()["heartbeats"].update_one({"_id": "worker"}, {"$currentDate": {"at": True}}, upsert=True)


def silent_worker() -> dict | None:
    """When the newest worker was last heard of, if that is too long ago; without a beat the start of this
    process counts."""
    last = next(get_db()["heartbeats"].aggregate([
        {"$match": {"_id": "worker"}}, {"$project": {"at": 1, "age": {"$subtract": ["$$NOW", "$at"]}}}]), None)
    at = UP_SINCE if last is None else last["at"].replace(tzinfo=dt.timezone.utc).timestamp()
    age = (time.time() - UP_SINCE) * 1000 if last is None else last["age"]
    if age <= WORKER_BEAT_STALE_MS:
        return None
    return {"id": "worker", "since": rule.stamp(at), "error": f"no heartbeat for {WORKER_BEAT_STALE_MS // 1000} s"}


def halted_processes(cap: int | None = rule.HALTED_LIST_CAP) -> list[dict]:
    """The halted process manager instances, as `haltedProcesses` lists them (1002 §3): at most
    `cap` per manager, None for all."""
    __HALTED_PROCESSES__


def health_body(probe: bool = True, cap: int | None = rule.HALTED_LIST_CAP) -> dict:
    """The 1002 §3 body of `GET /health` and `ops status`. With `probe`, every store probe and
    status read runs at once under the health deadline; a read that did not answer reads ERROR."""
    if not probe:
        return rule.health(cursor.IDS, cursor.rows(), {}, processes=halted_processes(cap), silent=silent_worker())
    deadline = time.monotonic() + HEALTH_READ_DEADLINE_MS / 1000
    checks = {"eventStore": _HEALTH_READS.submit(store.probe), "readStore": _HEALTH_READS.submit(probe_readstore)}
    rows, processes = _HEALTH_READS.submit(cursor.rows), _HEALTH_READS.submit(halted_processes, cap)
    silent = _HEALTH_READS.submit(silent_worker)
    status = {}
    for name, future in checks.items():
        try:
            _by(future, deadline)
            status[name] = "OK"
        except BaseException:
            status[name] = "ERROR"
    try:
        return rule.health(cursor.IDS, _by(rows, deadline), status, processes=_by(processes, deadline),
                           silent=_by(silent, deadline))
    except Exception as error:
        body = rule.health(cursor.IDS, [], status)
        body["status"].update(subscriptions="ERROR", processes="ERROR", worker="ERROR")
        log.error("a store gave no answer on /health: %s", rule.describe(error))
        return body


# -- the repair CLI ------------------------------------------------------------------------


class OpsError(Exception):
    def __init__(self, code: int, error: str, message: str) -> None:
        super().__init__(message)
        self.code, self.error, self.message = code, error, message


def _subscription(sid: str) -> None:
    if sid not in cursor.IDS:
        raise OpsError(2, "UNKNOWN_SUBSCRIPTION", f"no subscription {sid}; known: {', '.join(cursor.IDS)}")


def ops_status() -> tuple[int, dict]:
    body = health_body(probe=False, cap=None)
    body = {"status": {k: body["status"][k] for k in ("subscriptions", "processes", "worker")},
            "subscriptions": cursor.statuses(), **{k: body[k] for k in ("haltedSubscriptions", "haltedProcesses",
                                                                         "degraded")}}
    return (0 if not (body["haltedSubscriptions"] or body["haltedProcesses"] or body["degraded"]) else 1), body


def ops_alive() -> tuple[int, dict]:
    try:
        with open(HEARTBEAT) as file:
            beat = file.read().strip()
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(beat)
    except (OSError, ValueError, TypeError):
        return 1, {"alive": False, "beat": None}
    alive = age.total_seconds() * 1000 < HEARTBEAT_STALE_MS
    return (0 if alive else 1), {"alive": alive, "beat": beat}


def ops_verify() -> tuple[int, dict]:
    report = store.verify()
    return (0 if report["intact"] else 1), report


def _event(row: dict) -> dict:
    return {"id": str(row.get("event_id")), "type": row.get("event_type")}


def ops_retry(sid: str) -> tuple[int, dict]:
    _subscription(sid)
    row = cursor.REGISTRY.retry(sid)
    if row is None:
        raise OpsError(1, "NOT_HALTED", f"subscription {sid} is not halted")
    return 0, {"retried": sid, "event": _event(row)}


def ops_skip(sid: str, event_id: str) -> tuple[int, dict]:
    _subscription(sid)
    halted = cursor.REGISTRY.halted(sid)
    if halted is None:
        raise OpsError(1, "NOT_HALTED", f"subscription {sid} is not halted")
    if (str(halted.get("event_id")) != str(event_id) or halted.get("event_type") == rule.READ_AFTER
            or not str(event_id).isdigit()):
        raise OpsError(1, "WRONG_EVENT", f"subscription {sid} is halted at {halted.get('event_type')} "
                                         f"{halted.get('event_id')}, not at event {event_id}")
    row = cursor.REGISTRY.skip(sid, event_id)
    if row is None:
        raise OpsError(1, "NOT_HALTED", f"subscription {sid} is not halted")
    rule.log.critical("Subscription %s skips event %s (%s)", sid, event_id, row.get("event_type"))
    return 0, {"skipped": sid, "event": _event(row)}


def _process(pm: str):
    __PROCESS_LOOKUP__


def ops_retry_instance(pm: str, instance: str) -> tuple[int, dict]:
    done = _repaired(lambda: _process(pm).retry_instance(instance))
    return 0, {"retried": pm, "instance": instance, "inbox": done["inbox"]}


def ops_skip_instance(pm: str, instance: str, command_id: str) -> tuple[int, dict]:
    done = _repaired(lambda: _process(pm).skip_instance(instance, command_id))
    return 0, {"skipped": pm, "instance": instance, "command": done["command"], "event": done["event"],
               "inbox": done["inbox"]}


def _repaired(repair) -> dict:
    try:
        return repair()
    except Refused as refused:
        raise OpsError(2 if refused.code == "UNKNOWN_INSTANCE" else 1, refused.code, str(refused)) from None
'''

# The `_process` and `halted_processes` bodies with and without process managers.
PROCESS_IMPORT = "from shared import workers\nfrom shared.process_engine import Refused"
PROCESS_LOOKUP = '''manager = next((m for m in workers.PROCESS_MANAGERS if m.id == pm), None)
    if manager is None:
        raise OpsError(2, "UNKNOWN_PROCESS", f"no process manager {pm}")
    return manager'''
NO_PROCESS_LOOKUP = '''raise OpsError(2, "UNKNOWN_PROCESS", f"no process manager {pm}: this app has none")'''
HALTED_PROCESSES = "return [entry for manager in workers.PROCESS_MANAGERS for entry in manager.halted_instances(cap)]"
NO_HALTED_PROCESSES = "return []"
NO_PROCESS_IMPORT = '''

class Refused(Exception):
    code = ""'''

HEALTH = '''"""GET /health, /health/ready and /health/subscriptions (proposal 1001 M16): the stores and every
subscription and process instance, read from the stores only."""

from __future__ import annotations

from django.http import JsonResponse
from django.views.decorators.http import require_safe

from shared import app, cursor, errors, readiness
from shared import subscriptions as rule


@require_safe
def health(request):
    return JsonResponse(app.health_body())


@require_safe
def health_ready(request):
    """200 once the app takes commands and answers queries."""
    if app.within(readiness.is_ready):
        return JsonResponse({"ready": True})
    return readiness.starting("the app is not ready yet")


@require_safe
def health_subscriptions(request):
    try:
        found = app.within(cursor.rows)
    except Exception as error:
        return errors.answer(request, TimeoutError(rule.describe(error)))
    return JsonResponse(rule.subscriptions(cursor.IDS, found))
'''

READINESS = '''"""What a request has to wait for after a start: rows of an older release get the fields this one
sorts and searches by, and every subscription stores where it starts."""

from __future__ import annotations

import logging

from django.http import JsonResponse

from shared import cursor, errors
from shared.listening import all_up
__IMPORTS__

# every read model with the subscription that writes it
READ_MODELS: list = [
__MODELS__
]
PROCESS_MANAGERS: list = __MANAGERS__
_upgraded = False
_started = False
log = logging.getLogger("read_models")


def ensure_indexes() -> None:
    """Both roles make every index before they serve or write."""
    for _, model in READ_MODELS:
        model.ensure_indexes()
    for manager in PROCESS_MANAGERS:
        manager.ensure_indexes()


def upgrade_rows() -> None:
    """In the worker, before its projections write."""
    for _, model in READ_MODELS:
        model.upgrade()


def forget_deletes() -> None:
    """Drops the remembered deletes no event can ask for any more."""
    for sid, model in READ_MODELS:
        try:
            model.forget_deletes(cursor.load(sid))
        except Exception:
            log.warning("%s: the deletes were not cleared, the next round tries it again", model.name, exc_info=True)


def rows_upgraded() -> bool:
    """The worker has given every row the fields this release sorts and searches by."""
    global _upgraded
    if not _upgraded:
        _upgraded = all(model.upgraded() for _, model in READ_MODELS)
    return _upgraded


def subscriptions_started() -> bool:
    """The worker has stored where every subscription starts."""
    global _started
    if not _started:
        _started = cursor.started()
    return _started


def is_ready() -> bool:
    return all_up() and rows_upgraded() and subscriptions_started()


def starting(message: str) -> JsonResponse:
    body = {"error": "SERVICE_UNAVAILABLE", "message": message, "details": {"errorCode": "STARTING"}}
    return JsonResponse(body, status=503, headers={"Retry-After": "1"})


class Starting:
    """Middleware: rows without the fields of this release would miss in answers, and a command taken before
    the subscriptions know where they start would miss the policies that start at the end."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        if request.path.split("/")[1] == "health":
            return self.get_response(request)
        try:
            waiting = self._waiting(request)
        except Exception as error:
            return errors.answer(request, error)
        return starting(waiting) if waiting else self.get_response(request)

    @staticmethod
    def _waiting(request) -> str | None:
        if not rows_upgraded():
            return "the worker has not upgraded the read models yet"
        if request.method == "POST" and not subscriptions_started():
            return "the worker has not started its subscriptions yet"
        return None
'''

BOOT_COMMAND = '''"""The api role's start: probe every store, then create the read models' indexes (1001 M16)."""

from __future__ import annotations

from django.core.management.base import BaseCommand

from shared import app, readiness


class Command(BaseCommand):
    help = "Probe the stores (exit 78 on a configuration error) and create the read-model indexes."

    def handle(self, *args, **options):
        app.main()
        app.probe_stores()
        app.at_boot(readiness.ensure_indexes, "readStore indexes")
        self.stdout.write("stores ready")
'''

OPS_COMMAND = '''"""The repair CLI (proposal 1001 M16): `ops status [--alive]`, `ops retry <subscription>`,
`ops skip <subscription> <eventId>`, `ops retry-instance <pm> <instance>`,
`ops skip-instance <pm> <instance> <commandId>`, and where this app keeps the hash chain of the
event store itself `ops verify`. One JSON document on stdout; it talks to the stores only, never to
a running process."""

from __future__ import annotations

import json
import sys

from django.core.management.base import BaseCommand

from shared import app, store

USAGE = """usage: ops status [--alive]
       ops retry <subscription>
       ops skip <subscription> <eventId>
       ops retry-instance <pm> <instance>
       ops skip-instance <pm> <instance> <commandId>""" + ("\\n       ops verify" if store.verify else "")

COMMANDS = {
    ("status",): app.ops_status,
    ("status", "--alive"): app.ops_alive,
    **({("verify",): app.ops_verify} if store.verify else {}),
}
ARGUMENTS = {"retry": (1, app.ops_retry), "skip": (2, app.ops_skip), "retry-instance": (2, app.ops_retry_instance),
             "skip-instance": (3, app.ops_skip_instance)}


def answer(argv: list[str]) -> tuple[int, dict | None]:
    if tuple(argv) in COMMANDS:
        run, args = COMMANDS[tuple(argv)], []
    elif argv and argv[0] in ARGUMENTS and len(argv) - 1 == ARGUMENTS[argv[0]][0]:
        run, args = ARGUMENTS[argv[0]][1], argv[1:]
    else:
        return 64, None
    try:
        return run(*args)
    except app.OpsError as error:
        return error.code, {"error": error.error, "message": error.message}
    except Exception as error:
        code = "MISCONFIGURED" if app.rule.configuration(error) else "STORE_UNAVAILABLE"
        return 3, {"error": code, "message": app.rule.describe(error)}


class Command(BaseCommand):
    help = "Show and repair the subscriptions and process instances."

    def run_from_argv(self, argv):
        code, body = answer(argv[2:])
        if body is None:
            print(USAGE, file=sys.stderr)
        else:
            print(json.dumps(body))
        sys.exit(code)

    def handle(self, *args, **options):
        pass
'''

WORKER_COMMAND = '''"""The worker role (proposal 1001 M16): every subscription (read models, policies, process
manager feeds, outbound handlers) and the process engine, after a probe of every store and the
cursors. The first process prepares the stores and watches the others, which run the subscriptions:
one interpreter per core. When one of them ends or stands still, all end."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import functools
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from django.core.management.base import BaseCommand

from shared import app, cursor, feed, otel, readiness, store
from shared.rows import DELETED_SWEEP_MS
from shared import subscriptions as rule
__IMPORTS__

log = logging.getLogger("worker")
SUBSCRIPTIONS: list[feed.Subscription] = [
__SUBSCRIPTIONS__
]
PROCESS_MANAGERS: list = __MANAGERS__
HEARTBEAT_EVERY_MS = 5000
TURN_MS = 1000  # how often every loop says that it runs, and how often that is looked at
# what still runs at the stop deadline ends with the process: a silent read store gets no more than this
LAST_SAVE_MS = 1000


class Command(BaseCommand):
    help = "Run every subscription and the process engine."

    def add_arguments(self, parser):
        parser.add_argument("--part", type=int, default=None)
        parser.add_argument("--parts", type=int, default=None)
        parser.add_argument("--turns", type=int, default=None)
        parser.add_argument("--bell", type=int, default=None)

    def handle(self, *args, **options):
        otel.register()
        if options["part"] is not None:
            _die_with_parent()
            if options["bell"] is not None:
                store.rung_by(options["bell"])
            threading.Thread(target=feed.watch_standstills, daemon=True).start()
            asyncio.run(_run(*part_of(options["part"], options["parts"]), options["part"] == 0, options["turns"]))
            return
        signal.signal(signal.SIGTERM, lambda *_: os._exit(0))  # nothing runs yet
        _unbeat()  # a beat of an earlier run must not read alive before this one beats
        app.probe_stores()
        with _beating():
            app.at_boot(readiness.ensure_indexes, "readStore indexes")
            app.at_boot(readiness.upgrade_rows, "readStore rows")
            for manager in PROCESS_MANAGERS:
                app.at_boot(manager.carry_over, "readStore instances")
            app.at_boot(cursor.ensure, "subscription cursors")
            app.at_boot(cursor.check_stores, "event store")
        threading.Thread(target=_forget, daemon=True).start()
        _supervise(options["parts"] or worker_processes())


def _forget() -> None:
    """At the start and once an hour."""
    while True:
        readiness.forget_deletes()
        time.sleep(DELETED_SWEEP_MS / 1000)


def worker_processes() -> int:
    """WORKER_PROCESSES, else one per subscription (the engine counts once) up to six and the
    cores: one interpreter runs Python on one core."""
    wanted = os.environ.get("WORKER_PROCESSES")
    if wanted:
        return max(1, int(wanted))
    groups = len(_others()) + (1 if PROCESS_MANAGERS else 0)
    return max(1, min(6, os.cpu_count() or 1, groups))


def _engine_feeds() -> list:
    return [s for s in SUBSCRIPTIONS if PROCESS_MANAGERS and s.id.startswith("pm_")]


def _others() -> list:
    return [s for s in SUBSCRIPTIONS if s not in _engine_feeds()]


def part_of(part: int, parts: int) -> tuple[list, list]:
    """The subscriptions and engine rounds process `part` of `parts` runs; process 0 runs the
    engine with its managers' feeds (their commits re-arm its wake), the others split the rest."""
    if parts <= 1:
        return list(SUBSCRIPTIONS), list(PROCESS_MANAGERS)
    if PROCESS_MANAGERS:
        if part == 0:
            return _engine_feeds(), list(PROCESS_MANAGERS)
        return _others()[part - 1::parts - 1], []
    return SUBSCRIPTIONS[part::parts], []


def _supervise(parts: int) -> None:
    """Start the parts and wait: for the stop of the container, for a part that ends, for one that stands still."""
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    turns, said = os.pipe()
    os.set_blocking(turns, False)
    os.set_blocking(said, False)
    children, bells = [], []
    for part in range(parts):
        call, given = [sys.executable, sys.argv[0], "worker", f"--part={part}", f"--parts={parts}", f"--turns={said}"], [said]
        if store.listen is not None:
            rung, bell = os.pipe()
            os.set_blocking(bell, False)
            bells.append(bell)
            given.append(rung)
            call.append(f"--bell={rung}")
        children.append(subprocess.Popen(call, pass_fds=given, env=os.environ | _connections(part, parts)))
    store.let_go()
    if store.listen is not None:
        threading.Thread(target=store.listen, args=(functools.partial(_ring, bells),), daemon=True).start()
    missed: dict[int, int] = {}
    while not stop.wait(TURN_MS / 1000):
        ended = next((child for child in children if child.poll() is not None), None)
        still = _standing_still(turns, missed)
        if ended is None and still is None:
            continue
        log.critical("A part of the worker %s, the worker ends", "ended" if still is None else
                     f"stands still for {app.HEARTBEAT_STALE_MS // 1000} s")
        for child in children:
            child.kill()
        _unbeat()
        os._exit(1)
    for child in children:
        child.terminate()
    until = time.monotonic() + (feed.STOP_DEADLINE_MS + 1.5 * LAST_SAVE_MS) / 1000
    for child in children:
        try:
            child.wait(max(0.0, until - time.monotonic()))
        except subprocess.TimeoutExpired:
            child.kill()
    _unbeat()
    os._exit(0)


def _ring(bells: list[int]) -> None:
    for bell in bells:
        with contextlib.suppress(BlockingIOError):  # full: that part has a ring to come
            os.write(bell, b".")


CONNECTIONS = 13  # of the whole worker to a PostgreSQL event store, beside the one that listens


def _connections(part: int, parts: int) -> dict[str, str]:
    """The share of one part: each reads its feeds, only policies and process managers send commands."""
    feeds = max(1, 3 // parts)
    sending = [any(s.id.startswith(("policy_", "pm_")) for s in part_of(n, parts)[0]) for n in range(parts)]
    left = min(10, CONNECTIONS - feeds * parts) // max(1, sum(sending))
    share = {"DB_FEED_POOL_SIZE": str(feeds), "DB_POOL_SIZE": str(max(1, left) if sending[part] else 1)}
    return {name: os.environ.get(name) or size for name, size in share.items()}


def _standing_still(turns: int, missed: dict[int, int]) -> int | None:
    """The part whose loop said nothing for HEARTBEAT_STALE_MS. It counts its own looks and not the time, so
    a machine that slept is no loop that stands; neither is a part that a debugger paused."""
    try:
        for pid in os.read(turns, 65536).split():
            missed[int(pid)] = 0
    except BlockingIOError:
        pass
    for pid in missed:
        missed[pid] = 0 if _paused(pid) else missed[pid] + 1
        if missed[pid] * TURN_MS > app.HEARTBEAT_STALE_MS:
            return pid
    return None


def _paused(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] in ("T", "t")
    except OSError:
        return False


def _die_with_parent() -> None:
    parent = os.getppid()
    try:
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    except (AttributeError, OSError):
        log.debug("no signal at the end of the parent on this system")

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(1)
        os._exit(1)

    threading.Thread(target=watch, daemon=True).start()


def _unbeat() -> None:
    try:
        os.remove(app.HEARTBEAT)
    except OSError:
        pass


class _FeedOf:
    """What the timers of a process manager ask of its feed."""

    def __init__(self, sid: str) -> None:
        self.newest = functools.partial(store.newest, next(s.types for s in SUBSCRIPTIONS if s.id == sid))
        self.reached = functools.partial(feed.reached, sid)
        self.running = functools.partial(cursor.REGISTRY.runs, sid)


async def _run(subscriptions, managers, beat: bool, turns: int) -> None:
    loop, stop = asyncio.get_running_loop(), asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, stop.set)
    # a retrying handler sleeps in its thread: every subscription needs one of its own
    loop.set_default_executor(ThreadPoolExecutor(max_workers=2 * len(subscriptions) + 2 * len(managers) + 4))
    tasks = [asyncio.create_task(feed.run(s), name=f"feed of {s.id}") for s in subscriptions]
    tasks += [asyncio.create_task(asyncio.to_thread(m.run, _FeedOf(m.id)), name=f"engine of {m.id}") for m in managers]
    tasks.append(asyncio.create_task(_turn(turns), name="sign of life"))
    if beat:
        tasks.append(asyncio.create_task(_heartbeat(), name="heartbeat"))
        tasks.append(asyncio.create_task(asyncio.to_thread(_store_beat, rule.STOPPING), name="heartbeat in the read store"))
    stopped = asyncio.create_task(stop.wait())
    done, _ = await asyncio.wait([*tasks, stopped], return_when=asyncio.FIRST_COMPLETED)
    if stopped in done:
        threading.Thread(target=_stop, args=(managers,)).start()
        await asyncio.Event().wait()  # the feeds still need their loop
    for task in done:  # none of them ever ends: one that did is a bug, and the container restarts
        log.critical("The %s ended: %s", task.get_name(), task.exception() or "without an error")
    _unbeat()
    os._exit(1)


def _stop(managers) -> None:
    """Nothing new starts; what runs may finish, then the cursors are saved."""
    rule.STOPPING.set()
    deadline = time.monotonic() + feed.STOP_DEADLINE_MS / 1000

    def settle() -> None:
        feed.stop(deadline)
        for manager in managers:
            manager.stop(deadline)

    settling = threading.Thread(target=settle, daemon=True)
    settling.start()
    settling.join((feed.STOP_DEADLINE_MS + LAST_SAVE_MS) / 1000)
    os._exit(0)


async def _turn(said: int) -> None:
    while True:
        try:
            os.write(said, f"{os.getpid()} ".encode())
        except BlockingIOError:  # the one who reads it is paused
            pass
        await asyncio.sleep(TURN_MS / 1000)


async def _heartbeat() -> None:
    """Touch the heartbeat file while every part of the worker runs (`ops status --alive`)."""
    while True:
        _write_beat()
        await asyncio.sleep(HEARTBEAT_EVERY_MS / 1000)


@contextlib.contextmanager
def _beating():
    """The worker says that it lives while it boots: the upgrade of many rows takes long."""
    ended = threading.Event()
    beats = [threading.Thread(target=beat, args=(ended,), daemon=True) for beat in (_beat, _store_beat)]
    for beat in beats:
        beat.start()
    try:
        yield
    except BaseException:
        ended.set()
        beats[0].join()
        _unbeat()
        raise
    ended.set()


def _beat(ended: threading.Event) -> None:
    while not ended.is_set():
        _write_beat()
        ended.wait(HEARTBEAT_EVERY_MS / 1000)


def _write_beat() -> None:
    try:
        with open(f"{app.HEARTBEAT}.{os.getpid()}", "w") as beat:
            beat.write(rule.now())
        os.replace(beat.name, app.HEARTBEAT)  # never half written for the one who reads it
    except OSError as error:
        log.warning("heartbeat not written (%s)", error)


def _store_beat(ended: threading.Event) -> None:
    """For the api, which may run on another machine than the worker."""
    while not ended.is_set():
        try:
            app.beat()
        except Exception as error:
            log.debug("heartbeat not stored (%s)", rule.describe(error))
        ended.wait(app.WORKER_BEAT_EVERY_MS / 1000)
'''

START_SH = '''#!/bin/sh
# One image, three roles (proposal 1001 M16): APP_ROLE picks what this container runs.
set -e
case "$APP_ROLE" in
  api)
    python manage.py boot
    exec sh serve.sh
    ;;
  worker)
    exec python manage.py worker
    ;;
  all)
    python manage.py boot
    python manage.py worker &
    worker=$!
    sh serve.sh &
    server=$!
    trap 'kill -TERM $worker $server 2>/dev/null; wait $worker; wait $server; exit 0' TERM INT
    # one of the two without the other is no app: when one ends, the container ends and starts again
    while kill -0 $worker 2>/dev/null && kill -0 $server 2>/dev/null; do
      sleep 1 &
      wait $!
    done
    kill -TERM $worker $server 2>/dev/null
    exit 1
    ;;
  *)
    echo "APP_ROLE must be api, worker or all, not '${APP_ROLE}'" >&2
    exit 64
    ;;
esac
'''

OPS_SH = '''#!/bin/sh
# The repair CLI (proposal 1001 M16), in the worker image: docker compose exec worker ops status
cd /app && exec python manage.py ops "$@"
'''

DOCKERFILE = '''FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DJANGO_SETTINGS_MODULE=config.production

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN install -m 755 ops /usr/local/bin/ops

EXPOSE 8000
# APP_ROLE (api, worker or all) picks the role; start.sh starts the server last for the api
CMD ["sh", "-c", "exec sh start.sh"]
'''

COMPOSE_HEAD = '''# Generated stack (proposal 1001 M16): eventstore (__KIND__), readstore (MongoDB: read
# models, cursors, statuses, process instances), api (HTTP: commands, queries, /health)
# and worker (subscriptions and the process engine), one image in two roles. Reads are
# eventually consistent: the worker folds events into the rm_* collections the queries serve.
#
# To deploy: `docker compose -f compose.yaml up -d` with __SECRET__ in the environment or in a file .env.
# It publishes the api only. The readstore has no login: whoever is in this compose network can read and write it.
services:
'''

HEALTHCHECK_TIMES = '''      # every second while it starts, every 30 s once it answers (Docker Engine 25 or later)
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 120s
      start_interval: 1s
'''

READSTORE = '''  readstore:
    image: mongo:7
    volumes:
      - readstore-data:/data/db
    healthcheck:
      test: ["CMD", "mongosh", "--quiet", "--eval", "db.adminCommand('ping').ok"]
''' + HEALTHCHECK_TIMES + '''    restart: unless-stopped
'''

ROLE = '''  __ROLE__:
    build: .
    image: __IMAGE__
    # every app container gets the same share, so the api cannot starve the worker on a busy host
    cpus: "2"
    mem_limit: 1g
    environment:
      APP_ROLE: __ROLE__
__ENV__
    depends_on:
      eventstore:
        condition: service_healthy
      readstore:
        condition: service_healthy
__EXTRA__    # more than the 8 s the process takes for what it has begun
    stop_grace_period: 15s
    restart: unless-stopped
'''

API_EXTRA = '''    ports:
      - "8080:8000"
    healthcheck:
      test: ["CMD", "python", "-c", "import sys, urllib.request; sys.exit(urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status != 200)"]
''' + HEALTHCHECK_TIMES

WORKER_EXTRA = '''    healthcheck:
      # alive while the worker runs its feeds, also with a halt: a halt never restarts it
      test: ["CMD", "ops", "status", "--alive"]
''' + HEALTHCHECK_TIMES

COMPOSE_TAIL = '''
volumes:
  eventstore-data:
  readstore-data:
# compose starts nothing without this variable; a plain ${NAME:?} would stop the local stack too
secrets:
  eventstore:
    environment: __SECRET__
'''

COMPOSE_OVERRIDE = '''# Local work only: `docker compose up` reads this file by itself, `docker compose -f compose.yaml up` does not.
# It has a known secret for the event store, opens both stores to this machine and switches the domain console
# surface of 1003 on (/_dev/* and CORS); never deploy it. `!reset` needs Docker Compose 2.24 or later.
services:
  eventstore:
    secrets: !reset []
__EVENTSTORE__
  readstore:
    ports:
      - "127.0.0.1:27018:27017"

  api:
    environment:
      __VARIABLE__: __LOCAL__
      DEV_CONSOLE: "true"
    ports: !override
      - "127.0.0.1:8080:8000"

  worker:
    environment:
      __VARIABLE__: __LOCAL__
'''

MAKEFILE = '''.PHONY: up down logs api-logs worker-logs ops test

up:
\tdocker compose up -d --build

down:
\tdocker compose down -v --remove-orphans

logs:
\tdocker compose logs -f

api-logs:
\tdocker compose logs -f api

worker-logs:
\tdocker compose logs -f worker

ops:
\tdocker compose exec worker ops status

test:
\tpython -m pytest -q
'''

REQUIREMENTS = '''Django>=4.2,<5.2
pymongo>=4.6,<5
opentelemetry-api>=1.39,<2
opentelemetry-sdk>=1.39,<2
opentelemetry-exporter-otlp-proto-http>=1.39,<2
'''

ENV_EXAMPLE = '''# Copy to .env for host runs (`python manage.py ...`). In docker compose the services set
# these themselves; the published host ports are __HOST_PORTS__.
APP_ROLE=all
APP_DEBUG=1
DEV_CONSOLE=true
MONGO_URL=mongodb://127.0.0.1:27018
MONGO_DB=app
# OpenTelemetry: set the OTLP endpoint to export traces + metrics (off if unset)
# OTEL_EXPORTER_OTLP_ENDPOINT=http://lgtm:4318
# OTEL_SERVICE_NAME=app
'''


def fill(template: str, **values: str) -> str:
    for name, value in values.items():
        template = template.replace(f"__{name.upper()}__", value)
    return template
