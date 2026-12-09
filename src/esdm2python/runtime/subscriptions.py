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
DOMAIN_REFUSALS = frozenset({"ILLEGAL_TRANSITION", "GUARD_VIOLATION", "INVARIANT_VIOLATION", "SUBJECT_NOT_PRISTINE"})
# a subscription retrying for longer than this shows as degraded
DEGRADED_AFTER_MS = 300_000
# an event without an answer for this long shows as retrying, so a feed that stands still is seen
STANDSTILL_MS = 30_000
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


OTHER_STORE = "the event store is not the one this read store has read"


@dataclass(frozen=True)
class Outcome:
    """A step under the failure rule: `done` with its value (`troubled` when it failed before
    it passed), or not done: the subscription halted or stops, or the stored cursor is `past` the event."""

    done: bool
    value: object = None
    troubled: bool = False
    past: bool = False


class Verdict(StrEnum):
    """What follows a failed attempt: it is tried again, its feed has ended, or its event is done elsewhere."""

    AGAIN = "again"
    ENDED = "ended"
    PAST = "past"


class RecordGone(RuntimeError):
    """The subscription has no record its halt could be stored in: the worker ends, its next start makes it."""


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
_MONGO_RETRY_LABELS = ("RetryableWriteError", "TransientTransactionError")

# errno values of a connection refused, reset, aborted, closed or broken: the transport failed, not the answer
_TRANSPORT_ERRNOS = frozenset(getattr(errno, name) for name in (
    "ECONNREFUSED", "ECONNRESET", "ECONNABORTED", "EPIPE", "ENOTCONN", "ESHUTDOWN", "ETIMEDOUT",
    "EHOSTUNREACH", "EHOSTDOWN", "ENETUNREACH", "ENETDOWN", "ENETRESET") if hasattr(errno, name))
# the most links of a cause chain any read of an error walks
CAUSE_DEPTH = 32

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


def _chain(error: BaseException | None):
    """The error and what it was raised from; an error that only happened while another was
    handled says nothing about the store."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen and len(seen) < CAUSE_DEPTH:
        seen.add(id(error))
        yield error
        error = error.__cause__


def stop_signal(error: BaseException) -> bool:
    """The app's own shutdown, the one thing a lane lets pass instead of counting it on its event."""
    return issubclass(type(error), STOP_SIGNALS) and STOPPING.is_set()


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


def _link(error: BaseException) -> Kind | None:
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
    reaction is done) or FATAL (anything else: an attempt)."""
    return reading(error)[0]


UNREADABLE_ERROR = "unreadable error"


def reading(error: BaseException) -> tuple[Kind, str]:
    """Kind and text of anything thrown. Reading one can throw too: an unreadable link anywhere in
    the chain makes the whole judgement FATAL."""
    try:
        links = list(_chain(error))
        text = "; caused by ".join(_text(link) for link in links)
        for link in links:
            found = _link(link)
            if found is not None:
                return found, text
        return FATAL, text
    except Exception:
        return FATAL, UNREADABLE_ERROR


def _text(link: BaseException) -> str:
    code = getattr(link, "sqlstate", None) or getattr(link, "code", None)
    return f"{type(link).__name__}{' ' + code if isinstance(code, str) and code else ''}: {link}"


def describe(error: BaseException) -> str:
    """The error and every cause under it: a wrapper alone hides whether a lost race or a broken
    command stopped the feed."""
    return reading(error)[1]


def configuration(error: BaseException) -> bool:
    """A store refused this app's settings (credentials, a missing database): never transient."""
    try:
        return any(_misconfigured(link) for link in _chain(error))
    except Exception:
        return False


def _misconfigured(link: BaseException) -> bool:
    if isinstance(link, Misconfigured) or any(store.configuration(link) for store in STORES):
        return True
    return getattr(link, "code", None) in _MONGO_CONFIGURATION and _is_a(link, "OperationFailure")


def _is_a(error: BaseException, name: str) -> bool:
    return any(cls.__name__ == name for cls in type(error).__mro__)


def delay(attempt: int) -> float:
    """Seconds to wait before retry `attempt`: doubling from INITIAL_DELAY_MS up to MAX_DELAY_MS."""
    return min(MAX_DELAY_MS, INITIAL_DELAY_MS * 2 ** (max(attempt, 1) - 1)) / 1000


def stamp(seconds: float) -> str:
    """A time since 1970 as UTC text with milliseconds and `Z`."""
    moment = dt.datetime.fromtimestamp(seconds, dt.timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now() -> str:
    return stamp(time.time())


class Trouble:
    """A failing event of a subscription as its status shows it; `still` when it only has no answer yet."""

    def __init__(self, event: tuple[str, str], state: str, error: str, attempts: int, since: str,
                 still: bool = False) -> None:
        self.event, self.state, self.error = event, state, error
        self.attempts, self.since, self.still = attempts, since, still

    @property
    def shown(self) -> tuple:
        return failure_key(self.event), self.state, self.attempts, self.still

    def fields(self) -> dict:
        return {"state": self.state, "event_id": self.event[0], "event_type": self.event[1], "error": self.error,
                "attempts": self.attempts, "since": self.since}


class _Memory:
    """What this process knows of one subscription between its start and its repair."""

    def __init__(self, row: dict) -> None:
        self.lock = threading.Lock()  # the status writes of one subscription land in their order
        self.failures: dict[str, int] = {key: int(count) for key, count in (row.get("failures") or {}).items()}
        self.troubles: dict[str, Trouble] = {}
        self.started: dict[str, tuple[tuple[str, str], float]] = {}
        self.shown: tuple | None = None
        self.halted: Trouble | None = None
        self.ended = threading.Event()  # by a halt or a stop: nothing is tried again
        self.left_retrying = row.get("state") == RETRYING

    def oldest(self) -> Trouble | None:
        """Of all failing events the one that holds the cursor back, whichever lane failed last."""
        return min(self.troubles.values(), key=lambda trouble: _position(trouble.event[0]), default=None)


def durably(write: Callable[[], Any], refused: str = "retry", sleep=time.sleep) -> None:
    """Writes until the store takes it: a count or a halt that is lost would give an event fresh
    attempts. A refusal that is no outage is thrown on with `refused="throw"`."""
    attempt = 0
    while True:
        try:
            write()
            return
        except Exception as failure:
            if classify(failure) != TRANSIENT and refused == "throw":
                raise
            attempt += 1
            log.warning("a failure record is not stored yet (%s)", describe(failure))
            sleep(delay(attempt))


def halt_process(instances, insert: dict, halt: dict) -> None:
    """Halts one process instance in its collection; `insert` is its record when the step that halts it was its first.
    The first halt stays, and only `ops retry-instance` and `ops skip-instance` clear it."""
    halted, rest = {**halt, "since": now()}, {name: value for name, value in insert.items() if name not in ("_id", "halted")}

    def write() -> None:
        try:
            instances.update_one({"_id": insert["_id"], "halted": {"$in": [None, False]}},
                                 {"$set": {"halted": halted}, "$setOnInsert": rest}, upsert=True)
        except Exception as error:
            if not _is_a(error, "DuplicateKeyError"):
                raise

    durably(write, refused="throw")


class Registry:
    """The statuses of the subscriptions (1001 M6) over a durable status store: `get(sid)` reads a
    row, `put(sid, fields, unset, over)` writes fields of it where the stored row matches `over` and
    says whether one did, `rows()` lists them, `repair(...)` clears a halt. A transient failure is shown, never counted."""

    def __init__(self, statuses, sleep=None) -> None:
        self.statuses = statuses
        self.sleep = sleep or time.sleep
        self.paused = sleep  # a given one stands in for the pause between two attempts
        self._memory: dict[str, _Memory] = {}
        self._guard = threading.Lock()

    def _of(self, sid: str) -> _Memory:
        with self._guard:
            return self._memory.setdefault(sid, _Memory({}))

    def _durably(self, sid: str, fields: dict, unset=(), over: dict | None = None) -> None:
        durably(lambda: self.statuses.put(sid, fields, list(unset), _NOT_HALTED if over is None else over),
                sleep=self.sleep)

    def stored(self, sid: str) -> dict:
        return self.statuses.get(sid) or {}

    def halted(self, sid: str) -> dict | None:
        row = self.stored(sid)
        return row if row.get("state") == HALTED else None

    def runs(self, sid: str) -> bool:
        """The feed of this process is open, and no event of it fails or stands still."""
        mine = self._of(sid)
        return mine.halted is None and not (mine.ended.is_set() or mine.left_retrying or mine.troubles)

    def statuses_of(self, ids: list[str]) -> list[dict]:
        return listing(ids, self.statuses.rows())

    def register(self, sid: str) -> bool:
        """Load what the store keeps of a subscription: the failures counted so far. False while it
        is halted, which only a repair clears."""
        row = self.stored(sid)
        if row.get("state") == HALTED:
            return False
        with self._guard:
            self._memory[sid] = _Memory(row)
        return True

    def end(self, sid: str) -> None:
        """The feed ended: a failing event waits no longer and is not tried again."""
        self._of(sid).ended.set()

    def connected(self, sid: str) -> None:
        """The feed is open: a `retrying` that a stopped worker left behind ends without a new event."""
        mine = self._of(sid)
        if not mine.left_retrying:
            return
        with mine.lock:
            mine.left_retrying = False
            if not mine.troubles:
                self._durably(sid, running(), over={"state": RETRYING})

    def _show(self, sid: str, mine: _Memory) -> None:
        shown = mine.oldest()
        if mine.halted is not None or shown is None or shown.shown == mine.shown:
            return
        try:
            self.statuses.put(sid, shown.fields(), [], _NOT_HALTED)
            mine.shown = shown.shown
        except Exception as failure:  # the store may be the one that is away: the next attempt shows it
            mine.shown = None
            log.warning("subscription %s: status not stored (%s)", sid, describe(failure))

    def _remember(self, mine: _Memory, event: tuple[str, str], state: str, error: str, attempts: int,
                  since: str | None = None, still: bool = False) -> Trouble:
        before = mine.troubles.get(failure_key(event))
        kept = before.since if before is not None and before.state == state else since or now()
        found = mine.troubles[failure_key(event)] = Trouble(event, state, error, attempts, kept, still)
        return found

    def standstills(self, at: float | None = None) -> None:
        """Show every event without an answer for STANDSTILL_MS like a retry: nothing is counted, and
        an event that shows a failure keeps it. It waits for no lane."""
        at = time.time() if at is None else at
        with self._guard:
            all_of = list(self._memory.items())
        for sid, mine in all_of:
            for key, (event, since) in list(mine.started.items()):
                if at - since < STANDSTILL_MS / 1000 or not mine.lock.acquire(blocking=False):
                    continue
                try:
                    if key not in mine.started:
                        continue
                    before = mine.troubles.get(key)
                    if before is None:
                        error = f"no progress for {STANDSTILL_MS // 1000} s"
                        log.error("Subscription %s, event %s: %s", sid, event[0], error)
                        self._remember(mine, event, RETRYING, error, 0, stamp(since), still=True)
                    if before is None or before.still:
                        self._show(sid, mine)
                finally:
                    mine.lock.release()

    def retrying(self, sid: str, event: tuple[str, str], error: str, attempts: int) -> None:
        mine = self._of(sid)
        with mine.lock:
            self._remember(mine, event, RETRYING, error, attempts)
            self._show(sid, mine)

    def failed(self, sid: str, event: tuple[str, str], error: str, attempts: int) -> None:
        """A counted failure, stored before the next attempt, so a restart does not give fresh ones."""
        mine = self._of(sid)
        with mine.lock:
            self._remember(mine, event, RETRYING, error, attempts)
            mine.failures[failure_key(event)] = attempts
            shown = mine.oldest()
            if mine.halted is None and shown is not None:
                self._durably(sid, shown.fields() | {f"failures.{failure_key(event)}": attempts})
                mine.shown = shown.shown

    def passed(self, sid: str, event: tuple[str, str]) -> None:
        """The event passed after a failure: the next oldest failing event shows, or the subscription runs."""
        mine = self._of(sid)
        with mine.lock:
            key = failure_key(event)
            mine.troubles.pop(key, None)
            counted = mine.failures.pop(key, None) is not None
            if mine.halted is not None:
                return
            shown = mine.oldest()
            self._durably(sid, running() if shown is None else shown.fields(), [f"failures.{key}"] if counted else [])
            mine.shown = None if shown is None else shown.shown

    def halt(self, sid: str, event: tuple[str, str], error: str, attempts: int) -> bool:
        """Kept until `ops retry` or `ops skip`. The first one stays: an event that fails in another lane
        meanwhile is behind the cursor and comes again after the repair. False when the store is past the
        event already, by another worker or by `ops skip`."""
        mine = self._of(sid)
        with mine.lock:
            if mine.halted is not None:
                return True
            key = failure_key(event)
            mine.troubles.pop(key, None)
            trouble = self._remember(mine, event, HALTED, error, attempts)
            mine.failures[key] = attempts
            if self._halt_stored(sid, event, trouble.fields() | {f"failures.{key}": attempts}):
                mine.halted = trouble
                log.critical("Subscription %s halted at event %s (%s): %s; after a fix run `ops retry %s`, or "
                             "`ops skip %s %s` to pass over it", sid, event[0], event[1], error, sid, sid, event[0])
                return True
        log.warning("Subscription %s passes event %s, which the stored cursor is past: %s", sid, event[0], error)
        self.passed(sid, event)
        return False

    def _halt_stored(self, sid: str, event: tuple[str, str], fields: dict) -> bool:
        """Writes the halt; False when the stored cursor or `skipped` is past the event."""
        at = int(event[0]) if event[1] != READ_AFTER and event[0].isdigit() else None
        still_open = {} if at is None else {"skipped": {"$ne": event[0]},
                                            "$or": [{"position": {"$lt": at}}, {"position": None}]}
        attempt = 0
        while True:
            try:
                if self.statuses.put(sid, fields, [], _NOT_HALTED | still_open):
                    return True
                row = self.statuses.get(sid)
                if row is None:
                    raise RecordGone(f"the subscription {sid} has no record to store its halt in")
                if row.get("state") == HALTED:
                    return True
                position = row.get("position")
                if at is not None and (event[0] in (row.get("skipped") or ()) or (position is not None and position >= at)):
                    return False
                # neither: the record changed between the two calls, so the write is tried again
            except RecordGone:
                raise
            except Exception as failure:
                log.warning("the halt of %s is not stored yet (%s)", sid, describe(failure))
            attempt += 1
            self.sleep(delay(attempt))

    def retry(self, sid: str) -> dict | None:
        """`ops retry`: the halted event gets fresh attempts. None when the subscription is not halted
        (or no longer on the event it was read on)."""
        row = self.halted(sid)
        if row is None or not self.statuses.repair(sid, row.get("event_id"), running()):
            return None
        return row

    def skip(self, sid: str, event_id: str) -> dict | None:
        """`ops skip`: the worker passes over exactly this event, then runs on. None when it
        is not halted on that event; a failed read has no event to pass over."""
        row = self.halted(sid)
        if row is None or str(row.get("event_id")) != str(event_id) or row.get("event_type") == READ_AFTER:
            return None
        if not str(event_id).isdigit():
            return None
        if not self.statuses.repair(sid, row.get("event_id"), running(), skipped=str(event_id)):
            return None
        return row

    def attempt(self, sid: str, event: tuple[str, str], error: BaseException, tries: int) -> Verdict:
        """One failed attempt under the rule: shown, counted unless it is transient, then waited for.
        A failure that lands after the feed ended still counts, but nothing is tried again."""
        kind, text = reading(error)
        mine = self._of(sid)
        failures = mine.failures.get(failure_key(event), 0)
        if kind != TRANSIENT:  # a transient failure neither counts nor clears the count
            failures += 1
            if failures >= DETERMINISTIC_ATTEMPTS:
                return Verdict.ENDED if self.halt(sid, event, text, failures) else Verdict.PAST
            self.failed(sid, event, text, failures)
        elif not mine.ended.is_set():
            self.retrying(sid, event, text, failures)
        if mine.ended.is_set():
            return Verdict.ENDED
        wait = delay(tries)
        log.warning("Subscription %s retries event %s in %.1fs (%s: %s)", sid, event[0], wait,
                    "transient" if kind == TRANSIENT else f"failure {failures}/{DETERMINISTIC_ATTEMPTS}", text)
        if self.paused is not None:
            self.paused(wait)
        elif mine.ended.wait(wait):
            return Verdict.ENDED
        return Verdict.AGAIN

    def value_or_halt(self, sid: str, event_id: str, event_type: str, compute: Callable[[], Any], settle: bool = True,
                      troubled: bool = False, first: BaseException | None = None) -> Outcome:
        """Run a step of a subscription until it passes (done, with its value) or the subscription
        halts on it; `first` is the failure of a run the caller made itself. A step before the last of its event (`settle` false: the lane key) leaves the
        counts of the event until the event is handled."""
        event = (str(event_id), str(event_type))
        mine = self._of(sid)
        tries = 0
        while True:
            tries += 1
            try:
                if first is not None:
                    failed, first = first, None
                    raise failed
                value = compute()
            except BaseException as failure:  # whatever a handler throws is an attempt of its event
                if stop_signal(failure):
                    raise
                verdict = self.attempt(sid, event, failure, tries)
                if verdict != Verdict.AGAIN:
                    return Outcome(False, past=verdict == Verdict.PAST)
                continue
            key = failure_key(event)
            owed = troubled or key in mine.failures or key in mine.troubles
            if settle and owed:
                self.passed(sid, event)
            return Outcome(True, value, troubled=owed)

    def read_or_halt(self, sid: str, cursor: int | None, error: BaseException, tries: int) -> bool:
        """A failed read of the feed after `cursor` (1002 R7): the same rule on the event
        `{id: <cursor>, type: "read-after"}`. False once the subscription halted on it."""
        return self.attempt(sid, read_after(cursor), error, tries) == Verdict.AGAIN

    def handle_or_halt(self, sid: str, event_id: str, event_type: str, handle: Callable[[], Any],
                       troubled: bool = False) -> bool:
        """The last step of an event; False while the event is still open, halted or not."""
        event = (str(event_id), str(event_type))
        started = self._of(sid).started

        def watched() -> None:
            started[failure_key(event)] = (event, time.time())
            try:
                handle()
            finally:
                started.pop(failure_key(event), None)

        outcome = self.value_or_halt(sid, event_id, event_type, watched, troubled=troubled)
        return outcome.done or outcome.past


def read_after(cursor: int | None) -> tuple[str, str]:
    """The event a failed read is shown under: the cursor it reads after, `start` before the first."""
    return ("start" if cursor is None or cursor < 0 else str(cursor)), READ_AFTER


def failure_key(event: tuple[str, str]) -> str:
    """Where an event's count is kept: a failed read under `read:<cursor>`, apart from the event of that id."""
    return ("read:" if event[1] == READ_AFTER else "") + str(event[0])


# the stored states a lane may write over: a halt is cleared by a repair only
_NOT_HALTED = {"state": {"$ne": HALTED}}


def running() -> dict:
    return {"state": RUNNING, "event_id": None, "event_type": None, "error": None, "attempts": 0, "since": now()}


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
           processes: list[dict] | None = None, silent: dict | None = None) -> dict:
    """The `GET /health` body (1001 M16): the stores, every halted subscription and process
    instance, every subscription degraded by a long retry, and a worker that is `silent`."""
    entries = listing(ids, rows)
    halted = [{k: s[k] for k in ("id", "state", "event", "error", "attempts", "since")} for s in entries if s["state"] == HALTED]
    slow = degraded(ids, rows, at)
    processes = list(processes or [])
    return {
        "timestamp": now(),
        "status": {"httpApi": "OK", **status,
                   "subscriptions": "HALTED" if halted else "DEGRADED" if slow else "OK",
                   "processes": "HALTED" if processes else "OK",
                   "worker": "OK" if silent is None else "DEGRADED"},
        "haltedSubscriptions": halted,
        "haltedProcesses": processes,
        "degraded": slow if silent is None else [silent, *slow],
    }


def healthy(body: dict) -> bool:
    """Nothing halted or degraded: what `ops status` exits 0 on."""
    return not (body["haltedSubscriptions"] or body["haltedProcesses"] or body["degraded"])
