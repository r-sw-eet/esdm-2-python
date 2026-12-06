"""The emitted app's runtime around the subscriptions, the same on both event stores: the
cursor and status store (proposal 1001 M6, M7), the runner (M8), the process engine and the
outbound handlers (M11, M16), and the roles, health and repair CLI (M16).

Templates fill `__NAME__` placeholders (no `%` formatting), so their code stays plain Python.
"""

from __future__ import annotations

CURSOR = '''"""Cursors (proposal 1001 M7) and statuses (M6) of every subscription: one document per
subscription in the MongoDB collection `subscriptions`, `{_id, position, state, event_id,
event_type, error, attempts, since}`. The worker writes it; the api (`GET /health`) and `ops`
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

    def put(self, sid: str, fields: dict, unset=()) -> None:
        update: dict = {}
        if fields:
            update["$set"] = fields
        if unset:
            update["$unset"] = {name: "" for name in unset}
        if update:
            _rows().update_one({"_id": sid}, update, upsert=True)

    def rows(self) -> list[dict]:
        return [_status(row) for row in _rows().find({"_id": {"$in": IDS}})]

    def move(self, sid: str, position: int) -> None:
        save(sid, position)

    def repair(self, sid: str, event_id, fields: dict, position: int | None = None) -> bool:
        """Clear the halt on `event_id` only while it still stands, with its counts; a skip moves
        the cursor past it in the same write."""
        update: dict = {"$set": fields, "$unset": {"failures": ""}}
        if position is not None:
            update["$max"] = {"position": position}
        return _rows().update_one({"_id": sid, "state": "halted", "event_id": event_id}, update).matched_count == 1


REGISTRY = rule.Registry(MongoStatuses())


def load(sid: str) -> int | None:
    """The position of the last handled event; None before the first."""
    row = _rows().find_one({"_id": sid}, {"position": 1})
    return None if row is None or row.get("position") is None else int(row["position"])


def save(sid: str, at: int) -> None:
    """Move the cursor to `at`; it never moves back."""
    _rows().update_one({"_id": sid}, {"$max": {"position": int(at)}}, upsert=True)


def carry_over(old: str, new: str) -> bool:
    """Give `new` the cursor `old` had and drop `old`. False when `old` has none."""
    row = _rows().find_one({"_id": old})
    if row is None or row.get("position") is None:
        return False
    save(new, int(row["position"]))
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
        at = head if sid in AT_END and head is not None and head >= 0 else None
        try:
            _rows().update_one({"_id": sid, "position": {"$exists": False}}, {"$set": {"position": at}}, upsert=True)
        except DuplicateKeyError:  # another process set it first
            pass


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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

from shared import cursor, keyed, store
from shared import subscriptions as rule
from shared.events import Fed

log = logging.getLogger("subscriptions")
# seconds a halted subscription waits between two looks at its status
RELEASE_POLL_MS = 1000


@dataclass(frozen=True)
class Subscription:
    id: str
    types: frozenset  # the event types its handler takes; the others are passed over
    handle: Callable
    key: Callable  # the lane of an event, keyed.SKIP for one it does not touch


async def run(subscription: Subscription) -> None:
    """Run one subscription for as long as the worker lives."""
    pool = ThreadPoolExecutor(max_workers=keyed.IN_FLIGHT, thread_name_prefix=subscription.id)
    attempt = 0
    while True:
        try:
            started = await asyncio.to_thread(cursor.REGISTRY.register, subscription.id)
        except Exception as error:  # the status store is away: wait for it like for a read
            attempt += 1
            log.warning("subscription %s: status store not reachable (%s)", subscription.id, rule.describe(error))
            await asyncio.sleep(rule.delay(attempt))
            continue
        attempt = 0
        if started:
            await _feed(subscription, pool)
        await _resumed(subscription.id)


async def _resumed(sid: str) -> None:
    while True:
        try:
            if await asyncio.to_thread(cursor.REGISTRY.halted, sid) is None:
                return
        except Exception as error:
            log.warning("subscription %s: status store not reachable (%s)", sid, rule.describe(error))
        await asyncio.sleep(RELEASE_POLL_MS / 1000)


async def _feed(subscription: Subscription, pool: ThreadPoolExecutor) -> None:
    """Read and hand on until the subscription halts. A lane that halts while the feed is quiet
    ends the read at once, so a repair is seen within RELEASE_POLL_MS, not at the next event."""
    runner = keyed.Runner(functools.partial(cursor.save, subscription.id), pool)
    reader = asyncio.ensure_future(_read(subscription, runner))
    try:
        while not reader.done():
            await asyncio.wait({reader}, timeout=RELEASE_POLL_MS / 1000)
            if runner.halted and not reader.done():
                reader.cancel()
        await reader
    except asyncio.CancelledError:
        if not runner.halted or not reader.cancelled():
            raise
    finally:
        if not reader.done():  # the worker stops: the read stops with it
            reader.cancel()
    await asyncio.to_thread(runner.drain)


async def _read(subscription: Subscription, runner: keyed.Runner) -> None:
    sid = subscription.id
    counted: list = []
    attempt = 0
    failing, failed_at = False, None  # a feed without a cursor yet fails at None
    while True:
        after = runner.reached
        try:
            if after is None:
                after = await asyncio.to_thread(cursor.load, sid)
            # the store yields only after a read went through: the feed is open again
            async for item in store.observe(after, subscription.types):
                if failing:
                    await asyncio.to_thread(cursor.REGISTRY.read_passed, sid, failed_at)
                    failing, failed_at, counted, attempt = False, None, [], 0
                if not isinstance(item, Fed):
                    continue
                if not await _offer(subscription, runner, item.event):
                    return
            raise ConnectionError("the event stream ended")
        except Exception as error:
            await asyncio.to_thread(runner.drain)
            if runner.halted:
                return
            if not failing:
                failing, failed_at = True, after
            attempt += 1
            if not await asyncio.to_thread(cursor.REGISTRY.read_or_halt, sid, failed_at, error, attempt, counted):
                return


async def _skip(runner: keyed.Runner, position: int) -> bool:
    taken = runner.skip(position, wait=False)
    if taken is None:  # WINDOW events behind an open one: wait for room on a thread
        taken = await asyncio.to_thread(runner.skip, position)
    return taken


async def _offer(subscription: Subscription, runner: keyed.Runner, event) -> bool:
    """Hand one event on; False once the subscription halted."""
    sid = subscription.id
    if event.type not in subscription.types:
        log.debug("subscription %s passes over event %s of type %s", sid, event.id, event.type)
        return await _skip(runner, event.position)
    try:
        at = subscription.key(event)
    except Exception as error:  # an undecodable event: the lane key falls under the failure rule
        outcome = await asyncio.to_thread(cursor.REGISTRY.value_or_halt, sid, event.id, event.type,
                                          functools.partial(subscription.key, event), error)
        if not outcome.done:
            return False
        at = outcome.value
    if at is keyed.SKIP:
        return await _skip(runner, event.position)
    handle = functools.partial(cursor.REGISTRY.handle_or_halt, sid, event.id, event.type,
                               functools.partial(subscription.handle, event))
    taken = runner.offer(event.position, at, handle)
    if taken is None:  # IN_FLIGHT events open: wait for one on a thread
        taken = await asyncio.to_thread(runner.submit, event.position, at, handle)
    return taken
'''

APP = '''"""The app's roles and operator surface (proposal 1001 M16): `APP_ROLE` picks what a container
runs, every role probes its stores before it starts, `GET /health` and the repair CLI `ops`
read every status from the stores."""

from __future__ import annotations

import datetime as dt
import os
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from urllib.parse import urlsplit

from shared import cursor, store
from shared import subscriptions as rule
from shared.mongo import probe as probe_readstore
__PROCESS_IMPORT__



class Role(StrEnum):
    API = "api"
    WORKER = "worker"
    ALL = "all"


ROLES = tuple(Role)
USAGE, CONFIGURATION_ERROR = 64, 78
# a store that takes the connection but never answers must not hold a health route past this
HEALTH_READ_DEADLINE_MS = 2000
_HEALTH_READS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="health")
HEARTBEAT = os.environ.get("OPS_HEARTBEAT", "/tmp/esdm-worker.alive")
HEARTBEAT_STALE_MS = 30_000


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
            print(f"configuration error: {name}: host {host!r} is unknown", flush=True)
            sys.exit(CONFIGURATION_ERROR)
    at_boot(_prepared, "eventStore")
    at_boot(probe_readstore, "readStore")


def _prepared() -> None:
    store.prepare()
    store.probe()


def at_boot(step, name: str = "readStore") -> None:
    """A boot step under the probe rule: a configuration error ends the process with 78, any
    other error (an outage, a `not primary`, an index build that failed once) is waited out."""
    attempt = 0
    while True:
        try:
            step()
            return
        except Exception as error:
            if rule.configuration(error):
                print(f"configuration error: {name}: {rule.describe(error)}", flush=True)
                sys.exit(CONFIGURATION_ERROR)
            attempt += 1
            print(f"waiting for {name} ({rule.describe(error)})", flush=True)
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


def halted_processes(cap: int | None = rule.HALTED_LIST_CAP) -> list[dict]:
    """The halted process manager instances, as `haltedProcesses` lists them (1002 §3): at most
    `cap` per manager, None for all."""
    __HALTED_PROCESSES__


def health_body(probe: bool = True, cap: int | None = rule.HALTED_LIST_CAP) -> dict:
    """The 1002 §3 body of `GET /health` and `ops status`. With `probe`, every store probe and
    status read runs at once under the health deadline; a read that did not answer reads ERROR."""
    if not probe:
        return rule.health(cursor.IDS, cursor.rows(), {}, processes=halted_processes(cap))
    deadline = time.monotonic() + HEALTH_READ_DEADLINE_MS / 1000
    checks = {"eventStore": _HEALTH_READS.submit(store.probe), "readStore": _HEALTH_READS.submit(probe_readstore)}
    rows, processes = _HEALTH_READS.submit(cursor.rows), _HEALTH_READS.submit(halted_processes, cap)
    status = {}
    for name, future in checks.items():
        try:
            _by(future, deadline)
            status[name] = "OK"
        except BaseException:
            status[name] = "ERROR"
    try:
        return rule.health(cursor.IDS, _by(rows, deadline), status, processes=_by(processes, deadline))
    except Exception as error:
        body = rule.health(cursor.IDS, [], status)
        body["status"].update(subscriptions="ERROR", processes="ERROR")
        body["error"] = rule.describe(error) or "no answer within the health deadline"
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
    body = {"status": {k: body["status"][k] for k in ("subscriptions", "processes")},
            "subscriptions": cursor.statuses(), **{k: body[k] for k in ("haltedSubscriptions", "haltedProcesses",
                                                                         "degraded")}}
    return (0 if not (body["haltedSubscriptions"] or body["haltedProcesses"] or body["degraded"]) else 1), body


def ops_alive() -> tuple[int, dict]:
    try:
        beat = os.path.getmtime(HEARTBEAT)
    except OSError:
        return 1, {"alive": False, "beat": None}
    alive = (time.time() - beat) * 1000 < HEARTBEAT_STALE_MS
    stamp = dt.datetime.fromtimestamp(beat, dt.timezone.utc).isoformat()
    return (0 if alive else 1), {"alive": alive, "beat": stamp}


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
    definition, instances = _process(pm)
    if instances.load(instance) is None:
        raise OpsError(2, "UNKNOWN_INSTANCE", f"{pm} has no instance {instance}")
    halted = engine.retry_instance(instances, instance)
    if halted is None:
        raise OpsError(1, "NOT_HALTED", f"instance {instance} of {pm} is not halted")
    return 0, {"retried": pm, "instance": instance, "inbox": len(instances.parked(instance))}


def ops_skip_instance(pm: str, instance: str, command_id: str) -> tuple[int, dict]:
    definition, instances = _process(pm)
    record = instances.load(instance)
    if record is None:
        raise OpsError(2, "UNKNOWN_INSTANCE", f"{pm} has no instance {instance}")
    if engine.halted_entry(record) is None:
        raise OpsError(1, "NOT_HALTED", f"instance {instance} of {pm} is not halted")
    halted = engine.skip_instance(instances, instance, command_id)
    if halted is None:
        raise OpsError(1, "WRONG_COMMAND", f"instance {instance} of {pm} is halted on neither command nor event {command_id}")
    rule.log.critical("Process manager %s (%s) skips %s", pm, instance, command_id)
    return 0, {"skipped": pm, "instance": instance, "command": halted.get("command"), "event": halted.get("event"),
               "inbox": len(instances.parked(instance))}
'''

# The `_process` and `halted_processes` bodies with and without process managers.
PROCESS_IMPORT = "from shared import pm_engine as engine\nfrom shared import workers"
NO_PROCESS_IMPORT = "engine = None"
PROCESS_LOOKUP = '''definition = next((d for d in workers.PROCESS_MANAGERS if workers.IDS["pm:" + d.name] == pm), None)
    if definition is None:
        raise OpsError(2, "UNKNOWN_PROCESS", f"no process manager {pm}")
    return definition, workers.InstanceStore(definition.name)'''
NO_PROCESS_LOOKUP = '''raise OpsError(2, "UNKNOWN_PROCESS", f"no process manager {pm}: this app has none")'''
HALTED_PROCESSES = '''found: list[dict] = []
    for definition in workers.PROCESS_MANAGERS:
        found += engine.halted_instances(definition, workers.InstanceStore(definition.name), cap)
    return found'''
NO_HALTED_PROCESSES = "return []"

HEALTH = '''"""GET /health and GET /health/subscriptions (proposal 1001 M16): the stores and every
subscription and process instance, read from the stores only."""

from __future__ import annotations

from django.http import JsonResponse

from shared import app, cursor
from shared import subscriptions as rule


def health(request):
    return JsonResponse(app.health_body())


def health_subscriptions(request):
    try:
        found = app.within(cursor.rows)
    except Exception as error:
        return JsonResponse({"error": "SERVICE_UNAVAILABLE",
                             "message": "the read store gave no subscription states: "
                                        + (rule.describe(error) or "no answer within the health deadline"),
                             "details": {"errorCode": "STORE_UNAVAILABLE"}}, status=503)
    return JsonResponse(rule.subscriptions(cursor.IDS, found))
'''

BOOT_COMMAND = '''"""The api role's start: probe every store, then create the read models' indexes (1001 M16)."""

from __future__ import annotations

from django.core.management.base import BaseCommand

from shared import app


class Command(BaseCommand):
    help = "Probe the stores (exit 78 on a configuration error) and create the read-model indexes."

    def handle(self, *args, **options):
        app.main()
        app.probe_stores()
__ENSURE_INDEXES__
        self.stdout.write("stores ready")
'''

OPS_COMMAND = '''"""The repair CLI (proposal 1001 M16): `ops status [--alive]`, `ops retry <subscription>`,
`ops skip <subscription> <eventId>`, `ops retry-instance <pm> <instance>`,
`ops skip-instance <pm> <instance> <commandId>`. One JSON document on stdout; it talks to the
stores only, never to a running process."""

from __future__ import annotations

import json
import sys

from django.core.management.base import BaseCommand

from shared import app

USAGE = """usage: ops status [--alive]
       ops retry <subscription>
       ops skip <subscription> <eventId>
       ops retry-instance <pm> <instance>
       ops skip-instance <pm> <instance> <commandId>"""

COMMANDS = {
    ("status",): app.ops_status,
    ("status", "--alive"): app.ops_alive,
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
cursors. `--parts` spreads the subscriptions over processes, one interpreter per core."""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from django.core.management.base import BaseCommand

from shared import app, cursor, feed, otel
from shared import subscriptions as rule
__IMPORTS__

SUBSCRIPTIONS: list[feed.Subscription] = [
__SUBSCRIPTIONS__
]
TICKS = __TICKS__
HEARTBEAT_EVERY_MS = 5000


class Command(BaseCommand):
    help = "Run every subscription and the process engine."

    def add_arguments(self, parser):
        parser.add_argument("--part", type=int, default=None)
        parser.add_argument("--parts", type=int, default=None)

    def handle(self, *args, **options):
        otel.register()
        part, parts = options["part"], options["parts"]
        if part is None:  # the first process probes, prepares and starts the others
            _unbeat()  # a beat of an earlier run must not read alive before this one beats
            app.probe_stores()
__ENSURE_INDEXES__
            _ensure_cursors()
            parts = parts or worker_processes()
            children = [subprocess.Popen([sys.executable, sys.argv[0], "worker", f"--part={i}", f"--parts={parts}"])
                        for i in range(1, parts)]
            threading.Thread(target=_watch, args=(children,), daemon=True).start()
            part = 0
        else:
            threading.Thread(target=_orphaned, args=(os.getppid(),), daemon=True).start()
        asyncio.run(_run(*part_of(part, parts or 1), beat=part == 0))


def _ensure_cursors() -> None:
    attempt = 0
    while True:
        try:
            cursor.ensure()
            return
        except Exception as error:
            attempt += 1
            print(f"subscription cursors not ready ({rule.describe(error)})", flush=True)
            time.sleep(rule.delay(attempt))


def worker_processes() -> int:
    """WORKER_PROCESSES, else one per subscription (the engine counts once) up to six and the
    cores: one interpreter runs Python on one core."""
    wanted = os.environ.get("WORKER_PROCESSES")
    if wanted:
        return max(1, int(wanted))
    groups = len(_others()) + (1 if TICKS else 0)
    return max(1, min(6, os.cpu_count() or 1, groups))


def _engine_feeds() -> list:
    return [s for s in SUBSCRIPTIONS if TICKS and s.id.startswith("pm_")]


def _others() -> list:
    return [s for s in SUBSCRIPTIONS if s not in _engine_feeds()]


def part_of(part: int, parts: int) -> tuple[list, list]:
    """The subscriptions and engine rounds process `part` of `parts` runs; process 0 runs the
    engine with its managers' feeds (their commits re-arm its wake), the others split the rest."""
    if parts <= 1:
        return list(SUBSCRIPTIONS), list(TICKS)
    if TICKS:
        if part == 0:
            return _engine_feeds(), list(TICKS)
        return _others()[part - 1::parts - 1], []
    return SUBSCRIPTIONS[part::parts], []


def _watch(children) -> None:
    # one process gone leaves its subscriptions unread: end them all, the container restarts
    while all(child.poll() is None for child in children):
        time.sleep(1)
    for child in children:
        child.kill()
    _end()


def _orphaned(parent: int) -> None:
    while os.getppid() == parent:
        time.sleep(1)
    _end()


def _unbeat() -> None:
    try:
        os.remove(app.HEARTBEAT)
    except OSError:
        pass


def _end() -> None:
    """Stop beating at once and end the process: compose restarts the worker."""
    rule.STOPPING.set()
    _unbeat()
    os._exit(1)


async def _run(subscriptions, ticks, beat: bool) -> None:
    # a retrying handler sleeps in its thread: every subscription needs one of its own
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=2 * len(subscriptions) + len(ticks) + 4))
    tasks = [asyncio.create_task(feed.run(s)) for s in subscriptions] + [asyncio.create_task(_tick(fn)) for fn in ticks]
    if beat:
        tasks.append(asyncio.create_task(_heartbeat(tasks[:])))
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in done:  # a feed task never ends: one that did is a bug, and the container restarts
        print(f"worker task ended: {task.exception() or 'without an error'}", flush=True)
    _end()


async def _heartbeat(tasks) -> None:
    """Touch the heartbeat file while every task of this process runs (`ops status --alive`)."""
    while not any(task.done() for task in tasks):
        try:
            with open(app.HEARTBEAT, "w") as beat:
                beat.write(rule.now())
        except OSError as error:
            print(f"heartbeat not written ({error})", flush=True)
        await asyncio.sleep(HEARTBEAT_EVERY_MS / 1000)


async def _tick(engine) -> None:
    """Timers, the outbox and the inbox of the process engine (0006 §6, §7): a round every TICK_MS
    as the safety poll, and one at the earliest due timer, re-armed whenever a save woke it."""
    while True:
        poll_at = time.monotonic() + engine.TICK_MS / 1000
        ran_at = dt.datetime.now(dt.timezone.utc)
        try:
            await asyncio.to_thread(engine.tick)
        except Exception as error:
            print(f"process engine round failed ({rule.describe(error)})", flush=True)
        while (wait := await asyncio.to_thread(_until_next_round, engine, poll_at, ran_at)) > 0:
            woken = await asyncio.to_thread(engine.WOKEN.wait, wait)
            engine.WOKEN.clear()
            if not woken:
                break


def _until_next_round(engine, poll_at: float, ran_at: dt.datetime) -> float:
    """Seconds until the safety poll or the earliest due timer, whichever comes first; a timer
    the last round already saw due (one that keeps failing) waits for the poll, never spins."""
    wait = poll_at - time.monotonic()
    try:
        due = engine.earliest_due()
    except Exception:  # the safety poll stays: the next round reports the store's failure
        due = None
    if due is not None and due > ran_at:
        wait = min(wait, (due - dt.datetime.now(dt.timezone.utc)).total_seconds())
    return max(0.0, wait)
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
    exec sh serve.sh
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
# models, cursors, statuses, process instances), api (HTTP: commands, queries, /health, /_dev)
# and worker (subscriptions and the process engine), one image in two roles. Reads are
# eventually consistent: the worker folds events into the rm_* collections the queries serve.
services:
'''

READSTORE = '''  readstore:
    image: mongo:7
    ports:
      - "27018:27017"
    volumes:
      - readstore-data:/data/db
    healthcheck:
      test: ["CMD", "mongosh", "--quiet", "--eval", "db.adminCommand('ping').ok"]
      # every second while it starts, every 30 s once it answers (Docker Engine 25 or later)
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 120s
      start_interval: 1s
    restart: unless-stopped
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
__EXTRA__    restart: unless-stopped
'''

API_EXTRA = '''    ports:
      - "8080:8000"
    healthcheck:
      test: ["CMD", "python", "-c", "import sys, urllib.request; sys.exit(urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status != 200)"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 120s
      start_interval: 1s
'''

WORKER_EXTRA = '''    healthcheck:
      # alive while the worker runs its feeds, also with a halt: a halt never restarts it
      test: ["CMD", "ops", "status", "--alive"]
      # every second while it starts, every 30 s once it answers, like the stores
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 120s
      start_interval: 1s
'''

COMPOSE_TAIL = '''
# Domain console: this stack serves the 0004 dev contract (/_dev/*); point the
# esdm-vue-reader viewer at http://localhost:8080 for commands, read models and events.

volumes:
  eventstore-data:
  readstore-data:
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
SECRET_KEY=dev-insecure-key-do-not-use-in-production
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
