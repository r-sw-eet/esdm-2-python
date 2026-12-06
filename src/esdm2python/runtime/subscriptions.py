"""The failure rule (proposal 1001 M5) and the subscription registry (M6), the same on both stores.

A subscription (a read model's projection, a policy, a process manager's feed, an outbound
handler) hands each event to its handler. A transient failure (a lost race, an unreachable
store) is retried with backoff until it passes and counts nothing; any other failure is an
attempt, and the third halts that subscription on the event: its cursor stays before it,
nothing after it is handled, the others go on, and the halt is logged at critical level.

Attempts and halts are stored with the cursor (`subscriptions`), so the api process answers
`GET /health` while the worker runs the subscriptions, and a restart neither clears a halt
nor gives a failing event fresh attempts. Only the repair commands (`ops retry`, `ops skip`)
resume a halted subscription.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import errno
import http.client
import logging
import socket
import ssl
import threading
import time
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any, Callable, Protocol

DETERMINISTIC_ATTEMPTS = 3
INITIAL_DELAY_MS = 500
MAX_DELAY_MS = 30_000
TRANSIENT_CODES = frozenset({"CONCURRENCY_CONFLICT", "CONCURRENT_WRITE"})
# the domain said no (D12): final after one send. A refusal of the command itself (an invalid id,
# a malformed payload, a store schema conflict) is an attempt like any other failure.
DOMAIN_REFUSALS = frozenset({"ILLEGAL_TRANSITION", "GUARD_VIOLATION", "INVARIANT_VIOLATION"})
# a subscription retrying for longer than this shows as degraded
DEGRADED_AFTER_MS = 300_000
# halted instances one process manager lists on /health at most, by instance id; `ops status` lists all
HALTED_LIST_CAP = 100
# the event type a feed read failure is shown and counted on, with the cursor as its id
READ_AFTER = "read-after"
# what stops a thread from outside: the app's own shutdown when STOPPING is set, a stray one otherwise
STOP_SIGNALS = (KeyboardInterrupt, SystemExit, asyncio.CancelledError)
# set by the worker as it shuts down: a stop signal then ends a lane instead of failing its event
STOPPING = threading.Event()


class Kind(StrEnum):
    """What a failure is under the rule (1001 M5)."""

    TRANSIENT = "transient"
    REFUSAL = "refusal"
    FATAL = "fatal"


class SubscriptionState(StrEnum):
    RUNNING = "running"
    RETRYING = "retrying"
    HALTED = "halted"


TRANSIENT, REFUSAL, FATAL = Kind.TRANSIENT, Kind.REFUSAL, Kind.FATAL


class Misconfigured(RuntimeError):
    """A setting this app cannot run with (a missing variable, a host no resolver knows, a store
    schema held by other objects): never transient, the process ends with 78 at boot."""


@dataclass(frozen=True)
class Outcome:
    """A step under the failure rule: `done` with its value (`troubled` when it failed before
    it passed), or not done because the subscription halted on the event."""

    done: bool
    value: object = None
    troubled: bool = False


@dataclass(frozen=True)
class EventRef:
    id: str
    type: str | None


@dataclass(frozen=True)
class SubscriptionStatus:
    """One subscription in the shape of 1002 section 3."""

    id: str
    state: str
    event: EventRef | None
    error: str | None
    attempts: int
    since: str | None

    def json(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class HaltedProcess:
    """One halted process manager instance as `haltedProcesses` lists it (1002 section 3); `event`
    only when it halted on an incoming event rather than on its head command."""

    id: str
    instance: str
    command: EventRef | None
    event: EventRef | None
    error: str
    attempts: int
    since: str

    def json(self) -> dict:
        body = asdict(self)
        if self.command is not None:
            del body["event"]
        return body


class Subscription(Protocol):
    """What the feed runs (1001 M7): its id, the event types it takes, the lane of an event (None:
    nothing to wait for) and the handler; a halt stops only this subscription."""

    id: str
    types: frozenset[str] | None
    key: Callable[[Any], str | None]
    handle: Callable[[Any], None]
RUNNING, RETRYING, HALTED = SubscriptionState.RUNNING, SubscriptionState.RETRYING, SubscriptionState.HALTED
# document store driver classes for "no answer from the store"
_UNREACHABLE = frozenset({"ConnectionFailure", "AutoReconnect", "NetworkTimeout", "ServerSelectionTimeoutError"})
# document store error codes of a configuration error: unauthorized, authentication failed, and an
# index that exists under the same name with other keys or options (68, 85, 86)
_MONGO_CONFIGURATION = frozenset({13, 18, 68, 85, 86})
# a document store answer a later attempt gets past: a node stepping down, shutting down or not yet primary
_MONGO_TRANSIENT_CODES = frozenset({6, 7, 89, 91, 189, 9001, 10107, 11600, 11602, 13435, 13436})
_MONGO_RETRY_LABELS = ("RetryableWriteError", "TransientTransactionError", "ResetPool", "PoolRequstedRetry")

# errno values of a connection refused, reset, aborted, closed or broken: the transport failed, not the answer
_TRANSPORT_ERRNOS = frozenset(getattr(errno, name) for name in (
    "ECONNREFUSED", "ECONNRESET", "ECONNABORTED", "EPIPE", "ENOTCONN", "ESHUTDOWN", "ETIMEDOUT",
    "EHOSTUNREACH", "EHOSTDOWN", "ENETUNREACH", "ENETDOWN", "ENETRESET") if hasattr(errno, name))
# the most links of a cause chain any read of an error walks
CHAIN_LINKS = 32

log = logging.getLogger("subscriptions")

# the event store port (`shared.store`, with `classify` and `configuration`), registered by the app
STORES: list = []


def error_code(error: BaseException) -> str:
    details = getattr(error, "details", None)
    if callable(details):
        try:
            code = (details() or {}).get("errorCode")
        except Exception:
            code = None
        if code:
            return str(code)
    return str(getattr(error, "error_code", "") or "")


def _chain(error: BaseException):
    """The error and what it was raised from; an error that only happened while another was
    handled says nothing about the store."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen and len(seen) < CHAIN_LINKS:
        seen.add(id(error))
        yield error
        error = error.__cause__


def stop_signal(error: BaseException) -> bool:
    """The app's own shutdown, the one thing a lane lets pass instead of counting it on its event."""
    return isinstance(error, STOP_SIGNALS) and STOPPING.is_set()


def transport(error: BaseException) -> Kind | None:
    """By what failed: a connection refused, reset, closed by the peer or broken, or a body that
    ended early, is an outage (TRANSIENT); a TLS failure counts (FATAL); None for anything else."""
    if isinstance(error, (ssl.SSLZeroReturnError, ssl.SSLEOFError)):
        return TRANSIENT  # the peer closed the connection under TLS
    if isinstance(error, ssl.SSLError) or isinstance(getattr(error, "os_error", None), ssl.SSLError):
        return FATAL
    if isinstance(error, (ConnectionError, TimeoutError, asyncio.IncompleteReadError, http.client.IncompleteRead)):
        return TRANSIENT
    if isinstance(error, OSError) and error.errno in _TRANSPORT_ERRNOS:
        return TRANSIENT
    return None


def _link(error: BaseException) -> str | None:
    if isinstance(error, STOP_SIGNALS):  # an interrupt that is not the shutdown: the next attempt gets past it
        return TRANSIENT
    found = transport(error)
    if found is not None:
        return found
    if error_code(error) in TRANSIENT_CODES or getattr(error, "transient", False) is True:
        return TRANSIENT
    for store in STORES:
        found = store.classify(error)
        if found is not None:
            return found
    names = {cls.__name__ for cls in type(error).__mro__}
    if "PyMongoError" in names and _mongo_transient(error):
        return TRANSIENT
    if "OperationFailure" in names:  # the document store answered
        return FATAL
    if names & _UNREACHABLE or isinstance(error, (ConnectionError, TimeoutError, socket.gaierror)):
        return TRANSIENT
    if error_code(error) in DOMAIN_REFUSALS:
        return REFUSAL
    return None


def _mongo_transient(error: BaseException) -> bool:
    code = getattr(error, "code", None)
    if code in _MONGO_CONFIGURATION:
        return False
    labelled = getattr(error, "has_error_label", None)
    return code in _MONGO_TRANSIENT_CODES or (callable(labelled) and any(labelled(x) for x in _MONGO_RETRY_LABELS))


def classify(error: BaseException) -> Kind:
    """TRANSIENT (a later attempt gets past it), REFUSAL (the domain said no: final, the
    reaction is done) or FATAL (anything else: an attempt). The cause chain is walked first."""
    try:
        for link in _chain(error):
            found = _link(link)
            if found is not None:
                return found
    except Exception:  # an error that cannot be inspected is an attempt like any other
        return FATAL
    return FATAL


UNREADABLE_ERROR = "unreadable error"


def error_text(error: BaseException) -> str:
    """`Type: text`, or the fixed UNREADABLE_ERROR when reading the error throws."""
    try:
        return f"{type(error).__name__}: {error}"
    except Exception:
        return UNREADABLE_ERROR


def configuration(error: BaseException) -> bool:
    """A store refused this app's settings (credentials, a missing database): never transient."""
    for link in _chain(error):
        if isinstance(link, Misconfigured):
            return True
        if getattr(link, "code", None) in _MONGO_CONFIGURATION and "OperationFailure" in {
                cls.__name__ for cls in type(link).__mro__}:
            return True
        if any(store.configuration(link) for store in STORES):
            return True
    return False


def is_transient(error: BaseException) -> bool:
    return classify(error) == TRANSIENT


def is_refusal(error: BaseException) -> bool:
    return classify(error) == REFUSAL


def delay(attempt: int) -> float:
    """Seconds to wait before retry `attempt`: doubling from INITIAL_DELAY_MS up to MAX_DELAY_MS."""
    return min(MAX_DELAY_MS, INITIAL_DELAY_MS * 2 ** (max(attempt, 1) - 1)) / 1000


def describe(error: BaseException) -> str:
    """The error and every cause under it, so a wrapper never hides whether it was a lost race
    or a refused command."""
    parts, seen = [], set()
    while error is not None and id(error) not in seen and len(seen) < CHAIN_LINKS:
        seen.add(id(error))
        try:
            code = getattr(error, "sqlstate", None) or getattr(error, "code", None)
            text = f"{type(error).__name__}{' ' + code if isinstance(code, str) and code else ''}: {error}"
        except Exception:
            text = UNREADABLE_ERROR
        if not any(text in part for part in parts):
            parts.append(text)
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return "; caused by ".join(parts)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


class Registry:
    """The statuses of the subscriptions (1001 M6) over a durable status store (`statuses`):
    `get(sid)` reads a subscription's row, `put(sid, fields, unset)` writes fields of it,
    `rows()` lists them, `beat(sids, now)` marks them alive and `move(sid, position)` moves a
    cursor forward. A transient failure is shown, never counted."""

    def __init__(self, statuses, sleep=time.sleep) -> None:
        self.statuses = statuses
        self.sleep = sleep
        self._lock = threading.Lock()
        # per subscription: event id -> its retry status; the oldest (lowest position) is shown
        self._failing: dict[str, dict[str, dict]] = {}
        self._halted: set[str] = set()  # halted in this process: no lane's later report replaces the halt
        # per subscription: the (event, state, attempts) its stored retry status shows, so an outage
        # writes its status once, not once per retry
        self._shown: dict[str, tuple] = {}

    def _write(self, sid: str, fields: dict, unset: list[str] | None = None) -> bool:
        try:
            self.statuses.put(sid, fields, unset or [])
            return True
        except Exception as failure:  # a report of a retry; the next change writes it again
            log.warning("subscription %s: status not stored (%s)", sid, describe(failure))
            return False

    def _write_durably(self, sid: str, fields: dict, unset: list[str] | None = None) -> None:
        """A count or a halt must be stored: an unreachable store is waited for."""
        attempt = 0
        while True:
            try:
                self.statuses.put(sid, fields, unset or [])
                return
            except Exception as failure:
                attempt += 1
                log.warning("subscription %s: status not stored yet (%s)", sid, describe(failure))
                self.sleep(delay(attempt))

    def stored(self, sid: str) -> dict:
        return self.statuses.get(sid) or {}

    def halted(self, sid: str) -> dict | None:
        row = self.stored(sid)
        return row if row.get("state") == HALTED else None

    def statuses_of(self, ids: list[str]) -> list[dict]:
        return listing(ids, self.statuses.rows())

    def register(self, sid: str) -> bool:
        """Start (or restart) a subscription: False while it is halted, which only a repair clears."""
        if self.halted(sid) is not None:
            return False
        with self._lock:
            self._failing.pop(sid, None)
            self._halted.discard(sid)
            self._shown.pop(sid, None)
        row = self.stored(sid)
        if row.get("state") not in (None, RUNNING) or row.get("since") is None:
            self._write(sid, _RUNNING | {"since": now()})
        return True

    def _counted(self, sid: str, event: tuple[str, str]) -> int:
        """The real failures counted on this event so far, by any process."""
        return int((self.stored(sid).get("failures") or {}).get(failure_key(event), 0))

    @staticmethod
    def _oldest(mine: dict[str, dict]) -> dict:
        return min(mine.values(), key=lambda entry: _position(entry["event_id"]))

    def retrying(self, sid: str, event: tuple[str, str], error: str, attempts: int) -> None:
        """Show the subscription retrying: of all its failing events in flight, the oldest one,
        which holds the cursor back, whichever lane reported last. Status writes of one
        subscription are serialized, so a slow write never lands after a later one."""
        with self._lock:
            if sid in self._halted:
                return
            mine = self._failing.setdefault(sid, {})
            since = (mine.get(event[0]) or {}).get("since") or now()
            mine[event[0]] = {"state": RETRYING, "event_id": event[0], "event_type": event[1], "error": error,
                              "attempts": attempts, "since": since}
            shown = self._oldest(mine)
            key = (shown["event_id"], shown["state"], shown["attempts"])
            if self._shown.get(sid) == key:
                return
            if self._write(sid, shown):
                self._shown[sid] = key

    def passed(self, sid: str, event: tuple[str, str], clear: bool = True) -> None:
        """An event that failed before passed: its count goes (unless a later step of it is still
        to run); the subscription shows the next oldest failing event, or runs on."""
        with self._lock:
            mine = self._failing.get(sid, {})
            mine.pop(event[0], None)
            self._shown.pop(sid, None)
            halted = sid in self._halted
            shown = self._oldest(mine) if mine else _RUNNING | {"since": now()}
            self._write(sid, {} if halted else shown, [f"failures.{failure_key(event)}"] if clear else [])

    def failed(self, sid: str, event: tuple[str, str], error: BaseException, attempt: int, counted: list) -> bool:
        """One failed attempt on `event` under the rule: shown, counted unless transient (in
        `counted`, a one-item list the caller keeps per event), then waited for. False once
        the subscription halted on it."""
        kind = classify(error)
        if kind != TRANSIENT:  # a transient failure neither counts nor clears the count
            failures = (self._counted(sid, event) if not counted else counted[0]) + 1
            counted[:] = [failures]
            if failures >= DETERMINISTIC_ATTEMPTS:
                with self._lock:
                    self._failing.get(sid, {}).pop(event[0], None)
                self.halt(sid, event, describe(error), failures)
                return False
            self._write_durably(sid, {f"failures.{failure_key(event)}": failures})
        self.retrying(sid, event, describe(error), counted[0] if counted else 0)
        wait = delay(attempt)
        log.warning("Subscription %s retries event %s in %.1fs (%s: %s)", sid, event[0], wait,
                    "transient" if kind == TRANSIENT else f"failure {counted[-1]}/{DETERMINISTIC_ATTEMPTS}",
                    describe(error))
        self.sleep(wait)
        return True

    def halt(self, sid: str, event: tuple[str, str], error: str, attempts: int) -> None:
        """The oldest halted event stays shown: an operator sees where the subscription stopped."""
        with self._lock:  # read and write as one, so two lanes that halt at once keep the older event
            self._halted.add(sid)
            shown = self.halted(sid)
            if shown is None or _position(event[0]) < _position(shown.get("event_id")):
                self._write_durably(sid, {"state": HALTED, "event_id": event[0], "event_type": event[1],
                                          "error": error, "attempts": attempts, "since": now()})
        log.critical("Subscription %s halted at event %s (%s): %s; after a fix run `ops retry %s`, or "
                     "`ops skip %s %s` to pass over it", sid, event[0], event[1], error, sid, sid, event[0])

    def retry(self, sid: str) -> dict | None:
        """`ops retry`: the halted event gets fresh attempts. None when the subscription is not halted
        (or no longer on the event it was read on)."""
        row = self.halted(sid)
        if row is None or not self.statuses.repair(sid, row.get("event_id"), _RUNNING | {"since": now()}):
            return None
        return row

    def skip(self, sid: str, event_id: str) -> dict | None:
        """`ops skip`: pass over the event the subscription halted on, then run on. None when it
        is not halted on that event."""
        row = self.halted(sid)
        if row is None or str(row.get("event_id")) != str(event_id) or row.get("event_type") == READ_AFTER:
            return None
        if not str(event_id).isdigit():
            return None
        if not self.statuses.repair(sid, row.get("event_id"), _RUNNING | {"since": now()}, int(event_id)):
            return None
        return row

    def handle_or_halt(self, sid: str, event_id: str, event_type: str, handle,
                       first_error: BaseException | None = None, final: bool = True) -> bool:
        """Run `handle` under the rule; False once the subscription halted on this event. Only the
        `final` step of an event clears its stored count: a step before it (decoding, the lane
        key) that passes leaves the count of the event's handling as it is."""
        event = (str(event_id), str(event_type))
        counted: list = []
        attempt = 0
        error = first_error
        while True:
            if error is None:
                try:
                    handle()
                    with self._lock:
                        shown = event[0] in self._failing.get(sid, {})
                    if attempt or shown:
                        self.passed(sid, event, clear=final)
                    return True
                except BaseException as failure:  # whatever a handler throws is an attempt of its event
                    if stop_signal(failure):
                        raise
                    error = failure
            attempt += 1
            if not self.failed(sid, event, error, attempt, counted):
                return False
            error = None

    def value_or_halt(self, sid: str, event_id: str, event_type: str, compute,
                      first_error: BaseException | None = None) -> Outcome:
        """What a subscription works out per event before it handles it (the decoded event, its
        lane key), under the same rule: done with the value, or not done once it halted on the event."""
        found: list = []
        tries: list = []

        def step() -> None:
            tries.append(1)
            found.append(compute())

        if self.handle_or_halt(sid, event_id, event_type, step, first_error, final=False):
            return Outcome(True, found[-1], troubled=first_error is not None or len(tries) > 1)
        return Outcome(False)

    def read_or_halt(self, sid: str, cursor: int | None, error: BaseException, attempt: int, counted: list) -> bool:
        """A failed read of the feed after `cursor` (1002 R7): the same rule on the event
        `{id: <cursor>, type: "read-after"}`. False once the subscription halted on it."""
        return self.failed(sid, read_after(cursor), error, attempt, counted)

    def read_passed(self, sid: str, cursor: int | None) -> None:
        self.passed(sid, read_after(cursor))


def read_after(cursor: int | None) -> tuple[str, str]:
    """The event a failed read is shown under: the cursor it reads after, `start` before the first."""
    return ("start" if cursor is None or cursor < 0 else str(cursor)), READ_AFTER


def failure_key(event: tuple[str, str]) -> str:
    """Where an event's count is kept: a failed read under `read:<cursor>`, apart from the event of that id."""
    return ("read:" if event[1] == READ_AFTER else "") + str(event[0])


_RUNNING = {"state": RUNNING, "event_id": None, "event_type": None, "error": None, "attempts": 0}


def _seconds_since(stamp, at: dt.datetime) -> float | None:
    try:
        return (at - dt.datetime.fromisoformat(str(stamp))).total_seconds()
    except (TypeError, ValueError):
        return None


def _status(sid: str, row: dict) -> SubscriptionStatus:
    state = SubscriptionState(row.get("state") or RUNNING)
    stuck = state != RUNNING and row.get("event_id") is not None
    return SubscriptionStatus(
        sid, state, EventRef(str(row["event_id"]), row.get("event_type")) if stuck else None,
        row.get("error") if state != RUNNING else None,
        (row.get("attempts") or 0) if state != RUNNING else 0, row.get("since"))


def _position(event_id) -> tuple[int, str]:
    """Feed order of an event id: numeric ids by value, others after them by text."""
    text = str(event_id)
    return (int(text), "") if text.isdigit() else (2**63, text)


def halt_process(process: str, record: dict, error: str, attempts: int, command: dict | None = None,
                 event: dict | None = None) -> None:
    """Halt one process-manager instance (1002 §12): it applies nothing more until `ops
    retry-instance` or `ops skip-instance`; the caller stores `record`."""
    record["halted"] = {"command": command, "event": event, "error": error, "attempts": attempts, "since": now()}
    log.critical("Process manager %s (%s) halted: %s; after a fix run `ops retry-instance pm_%s_1 %s`",
                 process, record["_id"], error, process.replace("-", "_"), record["_id"])


def statuses(ids: list[str], rows: list[dict]) -> list[SubscriptionStatus]:
    """Every subscription the app declares, with its stored status (running when none is stored)."""
    stored = {row["id"]: row for row in rows}
    return [_status(sid, stored.get(sid) or {}) for sid in sorted(set(ids))]


def listing(ids: list[str], rows: list[dict]) -> list[dict]:
    """`statuses` as the JSON entries of 1002 section 3."""
    return [status.json() for status in statuses(ids, rows)]


def degraded(ids: list[str], rows: list[dict], at: dt.datetime | None = None) -> list[dict]:
    """Every subscription retrying for longer than DEGRADED_AFTER_MS: `{id, since, error}`."""
    at = at or dt.datetime.now(dt.timezone.utc)
    out = []
    for entry in listing(ids, rows):
        age = _seconds_since(entry["since"], at)
        if entry["state"] == RETRYING and age is not None and age * 1000 > DEGRADED_AFTER_MS:
            out.append({"id": entry["id"], "since": entry["since"], "error": entry["error"]})
    return out


def subscriptions(ids: list[str], rows: list[dict]) -> dict:
    """The `GET /health/subscriptions` body."""
    return {"subscriptions": listing(ids, rows)}


def health(ids: list[str], rows: list[dict], status: dict, at: dt.datetime | None = None,
           processes: list[dict] | None = None) -> dict:
    """The `GET /health` body (1001 M16): the stores, every halted subscription and process
    instance, and every subscription degraded by a long retry. Worker liveness is the heartbeat
    file of `ops status --alive`, not a field here."""
    entries = listing(ids, rows)
    halted = [{k: s[k] for k in ("id", "state", "event", "error", "attempts", "since")} for s in entries if s["state"] == HALTED]
    slow = degraded(ids, rows, at)
    processes = list(processes or [])
    return {
        "timestamp": now(),
        "status": {"httpApi": "OK", **status,
                   "subscriptions": "HALTED" if halted else "DEGRADED" if slow else "OK",
                   "processes": "HALTED" if processes else "OK"},
        "haltedSubscriptions": halted,
        "haltedProcesses": processes,
        "degraded": slow,
    }


def healthy(body: dict) -> bool:
    """Nothing halted or degraded: what `ops status` exits 0 on."""
    return not (body["haltedSubscriptions"] or body["haltedProcesses"] or body["degraded"])
