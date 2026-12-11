"""The event store seam (proposal 1001 section 3): what differs per target.

Each target emits the same app; only `shared/store.py` (M1, with the M15 `guard`), the event
store's compose service, its settings and its client library differ. Both store modules offer
the same functions with the same errors, so everything above them is shared.
"""

from __future__ import annotations

# The event every feed and the dev window see, the same on both stores (1001 M1 `StoreEvent`).
EVENTS = '''"""The store-neutral events: what the deciders emit and fold (`DomainEvent`), and a stored
event as the feeds and the dev window read it (`StoreEvent`, proposal 1001 M1)."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from shared import inputs

_TIME = re.compile(r"^(\\d{4}-\\d\\d-\\d\\dT\\d\\d:\\d\\d:\\d\\d)(?:\\.(\\d+))?([Zz]|[+-]\\d\\d:\\d\\d)$")

# the CloudEvents source of every event this app appends
SOURCE = "%(source)s"


@dataclass(frozen=True)
class DomainEvent:
    type: str
    data: dict = field(default_factory=dict)
    cause: str | None = None  # the reaction whose command wrote it, on a stored event


@dataclass(frozen=True)
class StoreEvent:
    """A stored event: `data` is its payload, unwrapped from the family envelope. `correlation_id`
    and `playhead` (the version of its subject) are read where the store keeps them, as nimbus's
    PostgreSQL event does."""

    id: str
    position: int
    type: str
    subject: str
    data: object
    time: str  # UTC with milliseconds and `Z`
    source: str = ""
    causation_id: str | None = None
    hash: str | None = None
    correlation_id: str | None = None
    playhead: int | None = None


@dataclass(frozen=True)
class Connected:
    """A feed item: the feed is open, after a read that went through."""


@dataclass(frozen=True)
class Fed:
    """A feed item: the event at `position`, whose payload the subscription decodes; None when nothing
    up to `position` is of a type the feed was asked for. `bytes` is the size of the text the store sent."""

    position: int
    event: StoreEvent | None
    hash: str | None = None
    bytes: int = 0


# what a store's `observe` yields (blueprint FeedItem: connected / {position, event})
FeedItem = Connected | Fed
CONNECTED = Connected()


# event type -> the JSON schema of its payload
SHAPES = %(shapes)s


class UndecodableEvent(ValueError):
    """An event of a handled type whose payload does not have its declared shape: a failed
    attempt, never applied or passed over (1002 §15)."""


def mismatch(type_: str, data) -> str | None:
    """Where a payload breaks the declared schema of its event type, None when it fits."""
    path, message = next(inputs.issues(SHAPES.get(type_, {"type": "object"}), data), (None, ""))
    return None if path is None else f"{inputs.at(path) or 'the payload'}: {message}"


def decoded(event: StoreEvent) -> dict:
    """The payload of an event a handler takes; raises when it breaks its declared schema."""
    found = mismatch(event.type, event.data)
    if found:
        raise UndecodableEvent(f"event {event.id} ({event.type}): {found}")
    return event.data


def written(events: list) -> list[dict]:
    """The payloads as they are stored; a write whose payload the app's own readers would refuse is
    refused (1002 §15)."""
    from shared.errors import EventSchemaMismatch

    payloads = []
    for event in events:
        found = mismatch(event.type, event.data)
        if found:
            raise EventSchemaMismatch(event.type, found)
        payloads.append(inputs.plain(event.data))
    return payloads


def unwrap(data) -> tuple[object, dict]:
    """The payload and the meta of the family envelope `{ payload, nimbusMeta }`; an event
    written by another app counts whole as payload."""
    if isinstance(data, dict) and "payload" in data and "nimbusMeta" in data:
        meta = data["nimbusMeta"]
        return data["payload"], meta if isinstance(meta, dict) else {}
    return data, {}


def store_time(value) -> str:
    """The instant of an RFC 3339 time with 0 to 9 fraction digits, cut to milliseconds, in UTC."""
    moment = value if isinstance(value, dt.datetime) else _parsed(str(value))
    moment = moment.replace(tzinfo=dt.timezone.utc) if moment.tzinfo is None else moment.astimezone(dt.timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parsed(text: str) -> dt.datetime:
    found = _TIME.match(text)
    if found is None:
        raise ValueError(f"not an RFC 3339 time: {text!r}")
    stamp, fraction, zone = found.groups()
    return dt.datetime.fromisoformat(f"{stamp}.{(fraction or '').ljust(6, '0')[:6]}{'+00:00' if zone in 'Zz' else zone}")
'''

# --------------------------------------------------------------------------- EventSourcingDB

ESDB_STORE = '''"""The event store port on EventSourcingDB (proposal 1001 M1, and the M15 `guard`).

Events go out in the family's shared envelope `data = { payload, nimbusMeta }` with the
CloudEvents type `<domain>.<aggregate>.<event>` and the subject `/<aggregate>/<id>`, so a
store written by any generator of the family stays interchangeable. The app speaks the v2 API:
an answer 200 is a stream of items, and an `error` item is judged by its code, never by its text.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlsplit

from eventsourcingdb import Client, ConnectionStalledError
from opentelemetry import propagate

from shared import inputs, otel
from shared.events import CONNECTED, SOURCE, DomainEvent, Fed, StoreEvent, store_time, unwrap, written
from shared.reaction import ulid
from shared.subscriptions import Misconfigured

KIND = "EventSourcingDB"
# the store takes no writes now; a later attempt gets past it
_AWAY = frozenset({"store-read-only", "disk-full", "restore-in-progress", "store-failed", "indexes-rebuilding"})
_SETTINGS = frozenset({"license-invalid", "capacity-exceeded"})


class FailureKind(StrEnum):
    UNREACHABLE = "unreachable"
    MISCONFIGURED = "misconfigured"
    CONFLICT = "conflict"
    REFUSED = "refused"


class StoreFailure(RuntimeError):
    """An answer of the store that is not a success: its HTTP status, the last part of the code of
    its `error` item (`reason`, empty for another status than 200) and its kind."""

    def __init__(self, status: int, text: str, what: str, reason: str = "") -> None:
        self.status = status
        self.text = text.strip()
        self.reason = reason
        self.kind = (FailureKind.MISCONFIGURED if status in (401, 403) or reason in _SETTINGS
                     else FailureKind.CONFLICT if reason == "precondition-violated"
                     else FailureKind.UNREACHABLE if status >= 500 or status == 429 or reason in _AWAY
                     else FailureKind.REFUSED)
        super().__init__(f"{what}: {reason or status} {self.text}")


class PreconditionFailed(StoreFailure):
    """A precondition of the append no longer held (a lost race); `which` is its index."""

    which: int | None = None


class EventRefused(StoreFailure):
    """The store refused an event itself (its schema): final, never a lost race."""


class EventTooLarge(StoreFailure, inputs.TooLarge):
    """The store takes no event of this size."""


class StreamEnded(ConnectionError):
    """The store ended a feed or cut an answer off (a restart, `server-shutting-down`): reconnect."""

    kind = FailureKind.UNREACHABLE


@dataclass
class Loaded:
    events: list[DomainEvent] = field(default_factory=list)
    version: str | None = None
    causations: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Precondition:
    type: str
    payload: dict


def is_subject_pristine(subject: str) -> Precondition:
    return Precondition("isSubjectPristine", {"subject": subject})


def is_subject_on_event_id(subject: str, event_id: str) -> Precondition:
    return Precondition("isSubjectOnEventId", {"subject": subject, "eventId": str(event_id)})


def is_subject_populated(subject: str) -> Precondition:
    return Precondition("isSubjectPopulated", {"subject": subject})


# the version a load returned is the subject's last event id on this store
is_subject_on_version = is_subject_on_event_id


def _url() -> str:
    return os.environ.get("ESDB_URL", "http://esdb:3000")


# the store sends a heartbeat every second: this long without a byte is a lost connection
STALL_MS = 10_000
# the time after which a lost race is not tried again
WRITE_DEADLINE_MS = 20_000


def client() -> Client:
    token = os.environ.get("ESDB_API_TOKEN")
    if not token:
        raise Misconfigured("ESDB_API_TOKEN must be set")
    return Client(_url(), token, stall_timeout=STALL_MS / 1000)


_LOCAL = threading.local()
_OPEN: list = []  # every thread's (loop, connection), closed at exit


@atexit.register
def _close_all() -> None:
    for loop, connection in list(_OPEN):
        with contextlib.suppress(Exception):
            if not loop.is_running() and not loop.is_closed():
                loop.run_until_complete(connection.__aexit__())
                loop.close()


def _run(call):
    """Run `call(connection)` on this thread's own event loop and open client: a new loop and
    connection per store call cost more than the call itself. A failed call reconnects next time."""
    state = getattr(_LOCAL, "state", None)
    if state is None:
        loop = asyncio.new_event_loop()
        connection = client()
        loop.run_until_complete(connection.__aenter__())
        state = _LOCAL.state = (loop, connection)
        _OPEN.append(state)
    loop, connection = state
    try:
        return loop.run_until_complete(call(connection))
    except StoreFailure:
        raise
    except BaseException:
        _LOCAL.state = None
        with contextlib.suppress(ValueError):
            _OPEN.remove(state)
        try:
            loop.run_until_complete(connection.__aexit__())
        finally:
            loop.close()
        raise


def _refusal(status: int, body: bytes, what: str) -> StoreFailure:
    """The failure of an answer with another status than 200."""
    # 413: a boundary was asked for a key that is larger than any event
    return (EventTooLarge if status == 413 else StoreFailure)(status, body.decode(errors="replace"), what)


_REFUSALS = {"precondition-violated": PreconditionFailed, "event-schema-violated": EventRefused,
             "event-too-large": EventTooLarge, "query-too-long": EventTooLarge}


def _failure(item: dict, what: str) -> Exception:
    """The failure an `error` item names by the last part of its code."""
    told = item.get("data") or {}
    reason, text = str(told.get("code") or "").rpartition("/")[2] or "unknown", str(told.get("description") or "")
    if reason == "server-shutting-down":
        return StreamEnded(f"{what}: {reason} {text}")
    error = _REFUSALS.get(reason, StoreFailure)(200, text, what, reason)
    if isinstance(error, PreconditionFailed):
        error.which = (told.get("details") or {}).get("precondition")
    return error


def _item(line: bytes, what: str) -> dict:
    try:
        return inputs.loads(line)
    except ValueError:
        if line.endswith(b"\\n"):
            raise
        raise StreamEnded(f"{what}: the answer broke off within a line") from None


async def _post(connection, path: str, body: dict, what: str) -> bytes:
    response = await connection.http_client.post(path=path, request_body=json.dumps(body))
    async with response:
        answer = await response.read()
        if response.status != 200:
            raise _refusal(response.status, answer, what)
        return answer


def _check_written(answer: bytes, what: str) -> None:
    """A refused write is a 200 too: it is stored only with an `end` item and without an `error` item."""
    ended = False
    for line in answer.splitlines(keepends=True):
        # the stored events come back and nobody reads them
        if line.startswith(b'{"type":"event",') or line.isspace():
            continue
        item = _item(line, what)
        if item.get("type") == "error":
            raise _failure(item, what)
        ended = ended or item.get("type") == "end"
    if not ended:
        raise StreamEnded(f"{what}: the answer broke off before its end")


async def _lines(connection, path: str, body: dict, what: str, beats: bool = False):
    """The items of a stream; an `error` item raises, and so does an answer without its `end` item. With
    `beats` the stream is a feed without an end: each heartbeat comes too, and every item says its size in `bytes`."""
    response = await connection.http_client.query(path=path, request_body=json.dumps(body))
    async with response:
        if response.status != 200:
            raise _refusal(response.status, await response.read(), what)
        ended = False
        async for line in response.read_lines():
            if line.isspace():
                continue
            message = _item(line, what)
            kind = message.get("type")
            if kind == "error":
                if not beats:
                    with contextlib.suppress(Exception):  # only a connection read to its end is used again
                        await response.read()
                raise _failure(message, what)
            if beats:
                message["bytes"] = len(line)
            elif kind == "end":
                ended = True
                continue
            elif kind == "heartbeat":
                continue
            yield message
        if not ended and not beats:
            raise StreamEnded(f"{what}: the answer broke off before its end")


def _event(raw: dict) -> StoreEvent:
    payload, meta = unwrap(raw.get("data"))
    causation, correlation = meta.get("causationid"), meta.get("correlationid")
    return StoreEvent(
        id=str(raw["id"]), position=int(raw["id"]), type=str(raw["type"]), subject=str(raw.get("subject", "")),
        data=payload, time=store_time(raw["time"]), source=str(raw.get("source", "")),
        hash=raw["hash"] if isinstance(raw.get("hash"), str) else None,
        causation_id=causation if isinstance(causation, str) else None,
        correlation_id=correlation if isinstance(correlation, str) else None,
    )


def load(subject: str) -> Loaded:
    """The subject's events (oldest first), the id of its newest one, and the reactions that wrote them."""

    async def _read(connection) -> Loaded:
        loaded = Loaded()
        body = {"subject": subject, "options": {"recursive": False}}
        async for message in _lines(connection, "/api/v2/data/read-events", body, "read"):
            if message.get("type") != "event":
                continue
            event = _event(message["data"])
            loaded.events.append(DomainEvent(event.type, event.data if isinstance(event.data, dict) else {}, event.causation_id))
            loaded.version = event.id
            if event.causation_id:
                loaded.causations.append(event.causation_id)
        return loaded

    return _run(_read)


def append(subject: str, events: list[DomainEvent], preconditions: list, causation: str | None = None,
           correlation: str | None = None) -> None:
    """Append a command's events under its subject when every precondition holds."""
    payloads = written(events)
    meta = {"correlationid": correlation or otel.correlation_id() or ulid()}
    if causation is not None:  # a reaction handled again finds its event by this
        meta["causationid"] = causation
    candidates = [{"source": SOURCE, "subject": subject, "type": e.type, "data": {"payload": payload, "nimbusMeta": meta}}
                  for e, payload in zip(events, payloads, strict=True)]
    with otel.write_events("eventsourcingdb", [len(json.dumps(c).encode()) for c in candidates]):
        carrier: dict[str, str] = {}
        propagate.inject(carrier)
        traced = {k: carrier[k] for k in ("traceparent", "tracestate") if k in carrier}
        body = {"events": [c | traced for c in candidates],
                "preconditions": [{"type": p.type, "payload": p.payload} for p in preconditions]}

        async def _append(connection) -> None:
            # the heartbeats of a slow write would keep it open for ever
            async with asyncio.timeout(STALL_MS / 1000):
                answer = await _post(connection, "/api/v2/data/write-events", body, "append")
            _check_written(answer, "append")

        _run(_append)


def head() -> int | None:
    """The id of the newest event in the store, None when it is empty (0007 §5)."""

    async def _head(connection) -> int | None:
        body = {"subject": "/", "options": {"recursive": True, "order": "antichronological"}}
        async for message in _lines(connection, "/api/v2/data/read-events", body, "head"):
            if message.get("type") == "event":
                return int(message["data"]["id"])
        return None

    return _run(_head)


def newest(types: frozenset | None = None) -> int | None:
    """The position a feed reaches with what is stored now; it passes over the events it does not take."""
    return head()


def hash_at(position: int) -> str | None:
    """The hash of the event at a position, None when there is none."""

    async def _hash_at(connection) -> str | None:
        bound = {"id": str(position), "type": "inclusive"}
        body = {"subject": "/", "options": {"recursive": True, "lowerBound": bound, "upperBound": bound}}
        found = None
        async for message in _lines(connection, "/api/v2/data/read-events", body, "read"):
            if message.get("type") == "event":
                found = _event(message["data"]).hash
        return found

    return _run(_hash_at)


def query(selector: str) -> list[tuple[str, dict]]:
    """The (type, payload) of every event an EventQL condition selects, oldest first."""

    async def _query(connection) -> list[tuple[str, dict]]:
        rows = []
        body = {"query": f"FROM e IN events WHERE {selector} PROJECT INTO e"}
        async for message in _lines(connection, "/api/v2/data/run-eventql-query", body, "query"):
            if message.get("type") == "row":
                row = message["data"]["value"]
                payload = unwrap(row.get("data"))[0]
                rows.append((int(row["id"]), str(row["type"]), payload if isinstance(payload, dict) else {}))
        return [(kind, payload) for _, kind, payload in sorted(rows, key=lambda row: row[0])]

    return _run(_query)


async def observe(after: int | None, types: set | None = None):
    """Every event after `after` (None or -1: from the first), then the new ones as they come,
    as FeedItems: CONNECTED once the stream is proven open, then `Fed` per event. Ends only by an error; a
    stream the store closes raises StreamEnded, so the caller reconnects. The store observes every type,
    so `types` is a hint only: the caller passes over the others."""
    options: dict = {"recursive": True}
    if after is not None and after >= 0:
        options["lowerBound"] = {"id": str(after), "type": "exclusive"}
    async with client() as connection:
        body = {"subject": "/", "options": options}
        # the status line proves nothing: a stream that opens and fails again goes on counting
        opened, connected = time.monotonic(), False
        async for message in _lines(connection, "/api/v2/data/observe-events", body, "observe", beats=True):
            event = _event(message["data"]) if message.get("type") == "event" else None
            if not connected and (event is not None or time.monotonic() - opened >= STALL_MS / 1000):
                connected = True
                yield CONNECTED
            if event is not None:
                yield Fed(event.position, event, event.hash, message["bytes"])
    raise StreamEnded("observe: the store ended the stream")


def recent(count: int) -> list[StoreEvent]:
    """The newest `count` events, newest first: the dev window's slice (1003)."""

    async def _read(connection) -> list[StoreEvent]:
        found = []
        body = {"subject": "/", "options": {"recursive": True, "order": "antichronological"}}
        async for message in _lines(connection, "/api/v2/data/read-events", body, "recent"):
            if message.get("type") == "event":
                found.append(_event(message["data"]))
                if len(found) >= count:
                    break
        return found

    return _run(_read)


def prepare() -> None:
    """Nothing to create: EventSourcingDB keeps its events without a schema."""


def hosts() -> list[str]:
    """The host names the store is reached by, for the boot check."""
    return [h for h in [urlsplit(_url()).hostname] if h]


TOKEN_VERIFIED = "io.eventsourcingdb.api.token-verified"


def probe() -> None:
    """A real authenticated call: the store is known by its token answer (never by a header), so a
    refused token or a stranger answering 2xx is a configuration error; silence past STALL_MS is not."""

    async def _verify(connection) -> bytes:
        return await _post(connection, "/api/v2/system/verify-token", {}, "verify the API token")

    body = _run(_verify)
    try:
        answer = json.loads(body.partition(b"\\n")[0])
    except ValueError:
        answer = None
    told = answer.get("data") if isinstance(answer, dict) else None
    if isinstance(told, dict) and answer.get("type") == "error" and told.get("code"):
        raise _failure(answer, "verify the API token")
    if not isinstance(told, dict) or told.get("type") != TOKEN_VERIFIED:
        raise Misconfigured(f"{_url()} is not an EventSourcingDB: its token answer is {body[:200].decode(errors='replace')!r}")


verify = None  # the store keeps and checks its own hash chain
listen = None  # an open stream brings the events, nothing has to wake a feed


def let_go() -> None:
    """Nothing is kept open between two calls that another process would miss."""


def unresolvable(error: BaseException) -> bool:
    """A host name the resolver does not know."""
    return isinstance(error, socket.gaierror) or type(error).__name__ == "ClientConnectorDNSError"


def configuration(error: BaseException) -> bool:
    """The store refused this app's token, or its license takes no more events: never transient."""
    return isinstance(error, StoreFailure) and error.kind is FailureKind.MISCONFIGURED


def classify(error: BaseException) -> str | None:
    """"transient", "fatal" or None (not a store answer) for one link of an error's cause chain."""
    if isinstance(error, (StreamEnded, ConnectionStalledError)):
        return "transient"
    if isinstance(error, StoreFailure):
        # a lost race (the write decides again) or a store that cannot answer now; a wrong token is fatal
        return "transient" if error.kind in (FailureKind.CONFLICT, FailureKind.UNREACHABLE) else "fatal"
    if unresolvable(error):
        return "transient"  # after boot a DNS blip; GET /health shows it degraded after 5 minutes
    names = {cls.__name__ for cls in type(error).__mro__}
    if names & {"ClientConnectionError", "ClientPayloadError", "ServerDisconnectedError"}:
        return "transient"
    return None
'''

ESDB_GUARD = '''

_ESCAPES = str.maketrans({'"': '\\\\"', "\\\\": "\\\\\\\\", "\\n": "\\\\n", "\\r": "\\\\r"})


def _literal(value) -> str:
    """EventQL knows the escapes of these four characters alone and takes every other one as it is: this is not JSON."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return f'"{value.translate(_ESCAPES)}"'
    raise inputs.BadInput("A boundary key is a text, a number or a boolean", error_code="UNSAFE_KEY")


def _selector(instances: list) -> str:
    clauses = [" AND ".join([f"e.type == {_literal(clause.type)}",
                             *(f"e.data.payload.{name} == {_literal(value)}" for name, value in clause.data.items())])
               for found in instances for clause in found.clauses]
    return " OR ".join(f"({clause})" for clause in dict.fromkeys(clauses))


def guard(instances: list, judge) -> Precondition:
    """0007 section 5: judge the events of all instances as of a read position, and bind the append to none of
    them arriving after it."""
    selector, newest = _selector(instances), head()
    judge(query(selector))
    return Precondition("isEventQlQueryTrue", {
        "query": f"FROM e IN events WHERE e.id AS INT > {-1 if newest is None else newest} AND ({selector}) "
                 "PROJECT INTO COUNT() == 0"})
'''

ESDB = {
    "name": "django-eventsourcingdb",
    "slug": "python-esdb",
    "kind": "EventSourcingDB",
    "module_store": "eventsourcingdb",
    "description": "Django + EventSourcingDB event store + MongoDB read models (CQRS, event-sourced, api and worker roles).",
    "store_source": ESDB_STORE,
    "guard_source": ESDB_GUARD,
    "requirements": "eventsourcingdb>=2.3.2,<3\n",
    "env": {"ESDB_URL": '"http://eventstore:3000"', "ESDB_API_TOKEN": '"${ESDB_API_TOKEN:-}"'},
    "secret": ("ESDB_API_TOKEN", "ESDB_API_TOKEN", "dev-insecure-token-do-not-use-in-production"),
    "env_example": "ESDB_URL=http://127.0.0.1:3000\nESDB_API_TOKEN=dev-insecure-token-do-not-use-in-production\n",
    "host_ports": "eventstore 3000 and readstore 27018",
    "service": '''  eventstore:
    image: thenativeweb/eventsourcingdb:1.3.0
    # the events live in a volume: a restarted store still holds what the cursors point at
    command:
      - run
      - --api-token=${ESDB_API_TOKEN:-}
      - --data-directory=/var/lib/esdb
      - --http-enabled
      - --https-enabled=false
    secrets: [eventstore]
    volumes:
      - eventstore-data:/var/lib/esdb
    healthcheck:
      test: ["CMD", "eventsourcingdb", "diagnostics", "--url", "http://localhost:3000", "--api-token", "${ESDB_API_TOKEN:-}"]
      # every second while it starts, every 30 s once it answers (Docker Engine 25 or later)
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 120s
      start_interval: 1s
    restart: unless-stopped
''',
    "local_service": '''    command:
      - run
      - --api-token=dev-insecure-token-do-not-use-in-production
      - --data-directory=/var/lib/esdb
      - --http-enabled
      - --https-enabled=false
      - --with-ui
    healthcheck:
      test: ["CMD", "eventsourcingdb", "diagnostics", "--url", "http://localhost:3000", "--api-token", "dev-insecure-token-do-not-use-in-production"]
    ports:
      - "127.0.0.1:3000:3000"
''',
    "readme": [
        "- **Event store**: **EventSourcingDB** (`shared/store.py`): a create appends with",
        "  `isSubjectPristine`, a mutate with `isSubjectOnEventId` on the event it decided on,",
        "  a boundary write with a bounded EventQL precondition. It speaks the v2 API (1.3.0 or",
        "  newer): a refused write is a `200` with an `error` item, read by its code:",
        "  `precondition-violated` is a lost race, `event-schema-violated` a refused event.",
    ],
}

# --------------------------------------------------------------------------- PostgreSQL

PG_STORE = '''"""The event store port on PostgreSQL (proposal 1001 M1, and the M15 `guard`).

One `eventstore` table: `id` is the global order, `playhead` the per-subject version that a
unique constraint guards, and `causation_id` the reaction that wrote the event. Every append
runs `eventstore_append` under advisory lock 4711, so ids commit in order (a feed reading
`id > cursor` never skips a late commit) and a boundary check sees every committed event.
Each event is hash-chained to its predecessor; `manage.py ops verify` checks the chain.
An append notifies the channel `eventstore`, which wakes the feeds at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import re
import select
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum

import psycopg
from psycopg.types.json import Jsonb, set_json_loads

from shared import inputs, otel
from shared.events import CONNECTED, SOURCE, DomainEvent, Fed, StoreEvent, store_time, written
from shared.reaction import ulid
from shared.subscriptions import OTHER_STORE, Misconfigured

set_json_loads(inputs.loads)
log = logging.getLogger("store")

KIND = "PostgreSQL"
APPEND_LOCK = 4711
SCHEMA_LOCK = 4712
CHANNEL = "eventstore"
FEED_PAGE = 100
# a page ends with the event that brings its payloads to this size, so old large events do not fill the memory
FEED_PAGE_BYTES = 8_388_608
POLL_INTERVAL_MS = 2000  # a feed waits this long for a notification before it reads again
# a feed page read without an answer this long is an outage: the store kept the connection and
# went silent, or every pooled connection hangs on one
READ_DEADLINE_MS = 10_000
PG_CONNECT_TIMEOUT_MS = 5000  # below READ_DEADLINE_MS, so a refused login surfaces as itself
# an append may wait behind a busy batch; a store that never answers still frees the writer as transient
WRITE_DEADLINE_MS = 20_000
# a schema statement that waits for the table holds up every statement behind it, so it gives up early
SCHEMA_LOCK_TIMEOUT_MS = 2000
# the server ends a transaction that is idle this long: a process that stands still cannot keep the append lock
IDLE_TRANSACTION_MS = 5000
GIVEN_UP_MS = 500  # what the server needs to end the connection of a call that was given up
VERIFY_PAGE = 5000  # rows of one read of `ops verify`
_COLUMNS = "id, subject, playhead, type, correlation_id, causation_id, payload, recorded_on, source, hash"
_READ_ONLY = "25006"  # the server takes no writes, as a former primary
# class 08 (connection) but a protocol violation, 57P01 to 57P03 (going down or starting), 53100, 53200 and 53300 (no disk,
# memory or connection left), 40001 and 40P01 (a lost transaction), 55P03 (a lock not given in time), 25P03 (an idle one),
# 57014 (a statement above its time)
_TRANSIENT = re.compile(f"08(?!P01)...|57014|57P0[123]|53[123]00|{_READ_ONLY}|40001|40P01|55P03|25P03")
# credentials, a missing database, table or column, a role without the rights, names that other objects hold
_CONFIGURATION = re.compile("28...|3D000|42501|42703|42P01|42P07|42710")
_PRECONDITION = "ES409"

TABLE = """
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject          TEXT        NOT NULL,
    playhead         BIGINT      NOT NULL,
    type             TEXT        NOT NULL,
    source           TEXT        NOT NULL,
    correlation_id   TEXT,
    causation_id     TEXT,
    payload          JSONB       NOT NULL,
    recorded_on      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    predecessor_hash TEXT,
    hash             TEXT,
    hash_version     INTEGER,
    CONSTRAINT eventstore_subject_playhead UNIQUE (subject, playhead)"""
# what a table of an earlier release may lack
ADDED = {"causation_id": "TEXT", "predecessor_hash": "TEXT", "hash": "TEXT", "hash_version": "INTEGER"}
OWN_COLUMNS = ("id", "subject", "playhead", "type", "source", "correlation_id", "payload", "recorded_on")
# index names are per schema, and IF NOT EXISTS passes over one of the name on another table
INDEXES = {
    "eventstore_subject_playhead": "btree (subject, playhead)",
    "eventstore_type_id": "btree (type, id)",
    "eventstore_payload": "gin (payload jsonb_path_ops)",
}


def _hash(row: str) -> str:
    """The one formula of the chain, version 1: the trigger writes with it, `verify` reads with it."""
    return f"""encode(sha256(convert_to(jsonb_build_array(
        {row}.predecessor_hash, {row}.id, {row}.subject, {row}.type, {row}.source, {row}.correlation_id,
        {row}.causation_id, {row}.payload,
        to_char({row}.recorded_on AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')
    )::text, 'UTF8')), 'hex')"""


# the triggers of a table fire in the order of their names: this one after that of an earlier release,
# so its values win, also when the earlier release boots again and makes its own
TRIGGER = "eventstore_hash_chain_v1"
OLDER_TRIGGER = "eventstore_hash_chain"

# each release calls the functions of its own version; a changed body needs a new version in its name
FUNCTIONS = {
    TRIGGER: ("() RETURNS trigger", f"""
BEGIN
    SELECT hash INTO NEW.predecessor_hash FROM eventstore WHERE id < NEW.id ORDER BY id DESC LIMIT 1;
    NEW.predecessor_hash := COALESCE(NEW.predecessor_hash, repeat('0', 64));
    NEW.hash_version := 1;
    NEW.hash := {_hash("NEW")};
    RETURN NEW;
END """),
    "eventstore_append_v1": ("""(
    p_lock BIGINT, p_subjects TEXT[], p_heads BIGINT[], p_subject TEXT, p_events JSONB,
    p_source TEXT, p_correlation TEXT, p_causation TEXT, p_unchanged JSONB DEFAULT NULL, p_position BIGINT DEFAULT NULL
) RETURNS VOID""", """
DECLARE
    head BIGINT;
    clause JSONB;
BEGIN
    -- each statement takes a fresh snapshot, so it sees what committed while this one waited
    PERFORM pg_advisory_xact_lock(p_lock);
    FOR i IN 1 .. COALESCE(array_length(p_subjects, 1), 0) LOOP
        SELECT COALESCE(MAX(playhead), 0) INTO head FROM eventstore WHERE subject = p_subjects[i];
        -- an expected head of -1 asks for a subject that holds events, whichever its head
        IF (p_heads[i] = -1 AND head = 0) OR (p_heads[i] <> -1 AND head <> p_heads[i]) THEN
            RAISE EXCEPTION USING ERRCODE = 'ES409', MESSAGE = 'state conflict', DETAIL = (i - 1)::text;
        END IF;
    END LOOP;
    FOR clause IN SELECT * FROM jsonb_array_elements(COALESCE(p_unchanged, '[]'::jsonb)) LOOP
        IF EXISTS (SELECT 1 FROM eventstore
                   WHERE id > p_position AND type = clause->>'type' AND payload @> (clause->'data')) THEN
            RAISE EXCEPTION USING ERRCODE = 'ES409', MESSAGE = 'state conflict';
        END IF;
    END LOOP;
    SELECT COALESCE(MAX(playhead), 0) INTO head FROM eventstore WHERE subject = p_subject;
    INSERT INTO eventstore (subject, playhead, type, source, correlation_id, causation_id, payload)
        SELECT p_subject, head + e.n, e.event ->> 'type', p_source, p_correlation, p_causation, e.event -> 'payload'
        FROM jsonb_array_elements(p_events) WITH ORDINALITY AS e(event, n)
        ORDER BY e.n;
    PERFORM pg_notify('eventstore', '');
END """),
    "eventstore_append_batch_v1": ("(p_items JSONB, p_lock BIGINT) RETURNS JSONB", """
DECLARE
    item JSONB;
    results JSONB := '[]'::jsonb;
    detail TEXT;
BEGIN
    -- one commit for the whole batch, one answer per append: a subtransaction each
    PERFORM pg_advisory_xact_lock(p_lock);
    FOR item IN SELECT * FROM jsonb_array_elements(p_items) LOOP
        BEGIN
            PERFORM eventstore_append_v1(
                p_lock,
                ARRAY(SELECT jsonb_array_elements_text(item->'subjects')),
                ARRAY(SELECT jsonb_array_elements_text(item->'heads')::bigint),
                item->>'subject', item->'events', item->>'source', item->>'correlation', item->>'causation',
                item->'unchanged', (item->>'position')::bigint);
            results := results || jsonb_build_array(NULL::jsonb);
        EXCEPTION WHEN OTHERS THEN
            GET STACKED DIAGNOSTICS detail = PG_EXCEPTION_DETAIL;
            results := results || jsonb_build_array(jsonb_build_object(
                'state', SQLSTATE, 'message', SQLERRM, 'detail', detail));
        END;
    END LOOP;
    RETURN results;
END """),
}

CATALOG = """
WITH store AS (SELECT to_regclass(quote_ident(current_schema()) || '.eventstore')::oid AS oid),
fields AS (SELECT a.attname, a.attnotnull FROM pg_attribute a, store
    WHERE a.attrelid = store.oid AND a.attnum > 0 AND NOT a.attisdropped)
SELECT (SELECT oid IS NOT NULL FROM store),
    ARRAY(SELECT attname::text FROM fields),
    ARRAY(SELECT attname::text FROM fields WHERE attnotnull),
    ARRAY(SELECT t.tgname::text FROM pg_trigger t, store WHERE t.tgrelid = store.oid AND NOT t.tgisinternal),
    (SELECT COALESCE(jsonb_object_agg(p.proname, p.prosrc), '{}') FROM pg_proc p
        WHERE p.pronamespace = current_schema()::regnamespace AND p.proname = ANY(%s)),
    (SELECT COALESCE(jsonb_object_agg(indexname, jsonb_build_array(tablename, indexdef)), '{}') FROM pg_indexes
        WHERE schemaname = current_schema() AND indexname = ANY(%s))
"""

VERIFY = f"""
WITH page AS (
    SELECT * FROM eventstore WHERE id > %(after)s AND id <= %(head)s ORDER BY id LIMIT {VERIFY_PAGE}
), chain AS (
    SELECT id, hash, %(sealed)s OR COALESCE(bool_or(hash_version = 1) OVER (ORDER BY id), false) AS sealed,
        hash_version IS DISTINCT FROM 1
            OR hash IS DISTINCT FROM {_hash("page")}
            OR predecessor_hash IS DISTINCT FROM
                COALESCE(lag(hash, 1, %(before)s::text) OVER (ORDER BY id), repeat('0', 64)) AS bad
    FROM page
)
SELECT count(*), max(id), (array_agg(hash ORDER BY id DESC))[1], min(id) FILTER (WHERE sealed AND bad),
    count(*) FILTER (WHERE sealed)
FROM chain
"""


class FailureKind(StrEnum):
    UNREACHABLE = "unreachable"
    MISCONFIGURED = "misconfigured"
    CONFLICT = "conflict"
    REFUSED = "refused"


class StoreFailure(RuntimeError):
    """A refusal of the store: `kind` says whether it is a lost race or the store refused the write."""

    kind = FailureKind.REFUSED


class PreconditionFailed(StoreFailure):
    """A precondition of the append no longer held (a lost race); `which` is its index."""

    kind = FailureKind.CONFLICT

    def __init__(self, which: int | None) -> None:
        super().__init__("state conflict" if which is None else f"state conflict: precondition {which}")
        self.which = which


class EventRefused(StoreFailure):
    """The store refused an event itself (a constraint): final, never a lost race."""


class ReadTimeout(TimeoutError):
    """The store gave no answer within the bound: transient, a later attempt gets past it."""


@contextlib.contextmanager
def _within(connection, deadline: float, what: str):
    """Bound one statement or transaction on `connection`: past the deadline its socket is shut,
    so a store that keeps the connection and stays silent fails the caller instead of holding it."""
    guard, state = threading.Lock(), {"cut": False, "done": False}

    def cut() -> None:
        with guard, contextlib.suppress(OSError):
            if not state["done"]:
                state["cut"] = True
                with socket.socket(fileno=os.dup(connection.pgconn.socket)) as link:
                    link.shutdown(socket.SHUT_RDWR)

    timer = threading.Timer(max(0.0, deadline - time.monotonic()), cut)
    timer.daemon = True
    timer.start()
    try:
        yield
    except psycopg.Error as error:
        if state["cut"]:
            raise ReadTimeout(f"{what}: the event store gave no answer in time") from error
        raise
    finally:
        timer.cancel()
        with guard:
            state["done"] = True
        if state["cut"]:
            connection.close()


@dataclass
class Loaded:
    events: list[DomainEvent] = field(default_factory=list)
    version: str | None = None
    causations: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Precondition:
    subject: str
    head: int  # 0: pristine, -1: populated, else the playhead it must still be on


@dataclass(frozen=True)
class Unchanged:
    """No event that one of the clauses selects was appended after `position`, the head a boundary check read."""

    clauses: list[dict]  # {"type", "data"}: the payload contains the data
    position: int


def is_subject_pristine(subject: str) -> Precondition:
    return Precondition(subject, 0)


def is_subject_on_playhead(subject: str, playhead: str) -> Precondition:
    return Precondition(subject, int(playhead))


def is_subject_populated(subject: str) -> Precondition:
    return Precondition(subject, -1)


# the version a load returned is the subject's playhead on this store
is_subject_on_version = is_subject_on_playhead


def conninfo() -> str:
    if not os.environ.get("DB_PASSWORD"):
        raise Misconfigured("DB_PASSWORD must be set")
    # with another isolation the snapshot is older than the append lock, and two writers both pass their check
    # the server ends a statement itself: one the app has given up would go on and hold its connection there
    limits = f"-c idle_in_transaction_session_timeout={IDLE_TRANSACTION_MS} -c statement_timeout={READ_DEADLINE_MS}"
    isolation = "-c default_transaction_isolation=read\\\\ committed"
    return psycopg.conninfo.make_conninfo(
        host=os.environ.get("DB_HOST", "eventstore"), port=os.environ.get("DB_PORT", "5432"),
        dbname=os.environ.get("DB_NAME", "app"), user=os.environ.get("DB_USER", "app"),
        password=os.environ["DB_PASSWORD"], connect_timeout=PG_CONNECT_TIMEOUT_MS // 1000, application_name="app",
        options=f"{limits} {isolation}",
    )


def _later(seconds: float, call) -> None:
    timer = threading.Timer(seconds, call)
    timer.daemon = True
    timer.start()


class _Slots:
    """In the order they were asked for: a plain semaphore lets a late caller pass one that waits."""

    def __init__(self, count: int) -> None:
        self.lock, self.free = threading.Lock(), count
        self.waiting: deque[threading.Event] = deque()

    def acquire(self, seconds: float) -> bool:
        with self.lock:
            if self.free > 0:
                self.free -= 1
                return True
            mine = threading.Event()
            self.waiting.append(mine)
        if mine.wait(seconds):
            return True
        with self.lock:
            if mine.is_set():  # given just now
                return True
            self.waiting.remove(mine)
            return False

    def release(self) -> None:
        with self.lock:
            if self.waiting:
                self.waiting.popleft().set()
            else:
                self.free += 1


class _Pool:
    """At most `size` connections per process, each lent for one statement or one transaction:
    no thread or feed keeps one for its life, so the count never grows with the threads. One that was given up
    counts until the server has ended its statement, so the server never holds more. After a deadline
    or a server that takes no writes, every later call gets a connection that was opened after it."""

    def __init__(self, size: int) -> None:
        self.slots = _Slots(size)
        self.lock = threading.Lock()
        self.idle: list = []
        self.age = 0

    @contextlib.contextmanager
    def within(self, milliseconds: float, what: str):
        """A connection for one call that ends after `milliseconds`, the wait for a free one included."""
        deadline = time.monotonic() + milliseconds / 1000
        if not self.slots.acquire(max(0.0, milliseconds / 1000)):
            raise ReadTimeout(f"{what}: no free connection to the event store in time")
        connection, lent, free = None, time.monotonic(), self.slots.release
        try:
            age = self.age
            connection = self._idle() or psycopg.connect(conninfo(), autocommit=True)
            with _within(connection, deadline, what):
                yield connection
            if not connection.closed and connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
                with self.lock:
                    if age == self.age:
                        self.idle.append(connection)
                        connection = None
        except Exception as error:
            if isinstance(error, ReadTimeout) or getattr(error, "sqlstate", None) == _READ_ONLY:
                _renew()
            if isinstance(error, ReadTimeout):
                still = max(0.0, lent + READ_DEADLINE_MS / 1000 - time.monotonic())
                free = functools.partial(_later, still + GIVEN_UP_MS / 1000, self.slots.release)
            raise
        finally:
            if connection is not None:
                with contextlib.suppress(Exception):
                    connection.close()
            free()

    def renew(self) -> None:
        with self.lock:
            self.age += 1
            stale, self.idle = self.idle, []
        for connection in stale:
            with contextlib.suppress(Exception):
                connection.close()

    def _idle(self):
        """An idle connection; one the server ended meanwhile has something to read and is dropped."""
        while True:
            with self.lock:
                connection = self.idle.pop() if self.idle else None
            if connection is None:
                return None
            if not connection.closed and not select.select([connection.pgconn.socket], [], [], 0)[0]:
                return connection
            connection.close()


COMMAND_POOL = 10
FEED_POOL = 3
_POOL = _Pool(int(os.environ.get("DB_POOL_SIZE", str(COMMAND_POOL))))
_FEED_POOL = _Pool(int(os.environ.get("DB_FEED_POOL_SIZE", str(FEED_POOL))))


def let_go() -> None:
    """Closes what this process has open and does not use."""
    _renew()


def _renew() -> None:
    """What ended one connection ended those of the other pool too."""
    _POOL.renew()
    _FEED_POOL.renew()


def _execute(sql: str, params=(), pool: _Pool = _POOL) -> list:
    with pool.within(READ_DEADLINE_MS, "a read") as connection, connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall() if cursor.description else []


def _execute_feed(sql: str, params=()) -> list:
    return _execute(sql, params, _FEED_POOL)


def hosts() -> list[str]:
    """The host names the store is reached by, for the boot check."""
    return [h for h in os.environ.get("DB_HOST", "eventstore").split(",") if h and not h.startswith("/")]


class SchemaMismatch(RuntimeError):
    """The database holds objects that keep the app's schema from being complete: never transient."""


@dataclass(frozen=True)
class Catalog:
    """What the database holds of the schema, read without a lock on the table."""

    present: bool
    columns: list[str]
    needed: list[str]
    triggers: list[str]
    functions: dict[str, str]
    indexes: dict[str, list[str]]


def _problems(have: Catalog) -> list[str]:
    """What no schema statement mends: a table or an index of the name that is not the event store's."""
    found = [f"index {name} is not the event store's: {definition}"
             for name, (table, definition) in have.indexes.items()
             if table != "eventstore" or INDEXES[name] not in definition]
    if have.present:
        lacking = [name for name in OWN_COLUMNS if name not in have.columns]
        if lacking:
            found.append(f"table eventstore has no column {', '.join(lacking)}")
        if "eventstore_subject_playhead" not in have.indexes:
            found.append("index eventstore_subject_playhead is missing")
    return found


def _missing(have: Catalog) -> list[str]:
    """The statements from what the database holds to this release, harmless when another process was first."""
    statements = []
    if not have.present:
        statements.append(f"CREATE TABLE IF NOT EXISTS eventstore ({TABLE})")
    else:
        changes = [f"ADD COLUMN IF NOT EXISTS {name} {kind}" for name, kind in ADDED.items() if name not in have.columns]
        for name in ("correlation_id", "predecessor_hash", "hash"):
            if name in have.needed:
                changes.append(f"ALTER COLUMN {name} DROP NOT NULL, ALTER COLUMN {name} DROP DEFAULT")
        if changes:
            statements.append(f"ALTER TABLE eventstore {', '.join(changes)}")
    for name, shape in INDEXES.items():
        if name not in have.indexes and name != "eventstore_subject_playhead":
            statements.append(f"CREATE INDEX IF NOT EXISTS {name} ON eventstore USING {shape}")
    for name, (signature, body) in FUNCTIONS.items():
        if have.functions.get(name) != body:
            statements.append(f"CREATE OR REPLACE FUNCTION {name}{signature} AS $body${body}$body$ LANGUAGE plpgsql")
    if TRIGGER not in have.triggers:
        statements.append(f"CREATE OR REPLACE TRIGGER {TRIGGER} BEFORE INSERT ON eventstore "
                          f"FOR EACH ROW EXECUTE FUNCTION {TRIGGER}()")
    if OLDER_TRIGGER in have.triggers:
        statements.append(f"DROP TRIGGER IF EXISTS {OLDER_TRIGGER} ON eventstore")
    return statements


def prepare() -> None:
    """Once at boot, before the first probe: brings an empty or older store up to this release. A
    complete schema is only read: a schema statement would queue behind a long reader, and every
    statement of the app behind that."""
    have = Catalog(*_execute(CATALOG, (list(FUNCTIONS), list(INDEXES)))[0])
    problems = _problems(have)
    if problems:
        raise SchemaMismatch(f"PostgreSQL schema: {'; '.join(problems)}")
    statements = _missing(have)
    if not statements:
        return
    # one message and so one transaction: a server that takes longer than this process waits completes it
    limits = f"set_config('lock_timeout', '{SCHEMA_LOCK_TIMEOUT_MS}', true), set_config('statement_timeout', '0', true)"
    with _POOL.within(WRITE_DEADLINE_MS, "the schema") as connection:
        connection.execute("; ".join([f"SELECT {limits}", f"SELECT pg_advisory_xact_lock({SCHEMA_LOCK})", *statements]))


def _event(row) -> StoreEvent:
    position, subject, playhead, kind, correlation, causation, payload, recorded, source, hash_ = row
    return StoreEvent(id=str(position), position=int(position), type=kind, subject=subject, data=payload,
                      time=store_time(recorded), source=source, causation_id=causation, hash=hash_,
                      correlation_id=correlation, playhead=int(playhead))


def load(subject: str) -> Loaded:
    """The subject's events (oldest first), its playhead, and the reactions that wrote them."""
    loaded = Loaded()
    for row in _execute(f"SELECT {_COLUMNS} FROM eventstore WHERE subject = %s ORDER BY playhead", (subject,)):
        event = _event(row)
        loaded.events.append(DomainEvent(event.type, event.data if isinstance(event.data, dict) else {}, event.causation_id))
        loaded.version = str(event.playhead)
        if event.causation_id:
            loaded.causations.append(event.causation_id)
    return loaded


def _refused(error: psycopg.Error) -> Exception:
    if error.sqlstate == _PRECONDITION:
        detail = error.diag.message_detail
        return PreconditionFailed(int(detail) if detail and detail.isdigit() else None)
    if isinstance(error, psycopg.errors.UniqueViolation):
        return PreconditionFailed(None)  # an append without the lock lost the playhead race
    if isinstance(error, (psycopg.IntegrityError, psycopg.DataError)):
        return EventRefused(f"{type(error).__name__}: {error}")  # a constraint of the store refused an event
    return error


APPEND_BATCH = 32  # appends sharing one commit at most; PostgreSQL keeps 64 subtransactions per transaction


class _Queued:
    """One append waiting for its turn in a shared commit (group commit)."""

    def __init__(self, item: dict) -> None:
        self.item = item
        self.deadline = time.monotonic() + WRITE_DEADLINE_MS / 1000
        self.done = threading.Event()
        self.error: BaseException | None = None

    def answer(self, error: BaseException | None) -> None:
        self.error = error
        self.done.set()


def _batch_result(result: dict | None) -> BaseException | None:
    """The per-item answer of `eventstore_append_batch`: None when the append committed."""
    if result is None:
        return None
    state, message, detail = result["state"], result["message"], result.get("detail")
    if state == _PRECONDITION:
        return PreconditionFailed(int(detail) if detail and detail.isdigit() else None)
    try:
        error = psycopg.errors.lookup(state)(message)
    except KeyError:
        error = psycopg.Error(f"{state}: {message}")
    return _refused(error)


def _append_batch(batch: list[_Queued]) -> None:
    try:
        left = max(queued.deadline for queued in batch) - time.monotonic()
        with _POOL.within(left * 1000, "an append") as connection:
            # both in one message: one round trip and one transaction, and the limit ends with it
            cursor = psycopg.ClientCursor(connection)
            cursor.execute("SELECT set_config('statement_timeout', %s, true); SELECT eventstore_append_batch_v1(%s, %s)",
                           (str(max(1, int(left * 1000))), Jsonb([q.item for q in batch]), APPEND_LOCK))
            cursor.nextset()
            results = cursor.fetchone()[0]
    except Exception as error:
        # after a lost connection nobody knows whether the batch is stored: sent again, it would refuse itself
        if len(batch) == 1 or classify(error) != "fatal":
            refused = _refused(error) if isinstance(error, psycopg.Error) else error
            for queued in batch:  # an outage or a timeout answers every append of the batch alike
                queued.answer(refused)
            return
        # the statement as a whole failed (a payload the store refuses): each append answers for itself
        for queued in batch:
            _append_batch([queued])
        return
    if any(result is not None and result["state"] == _READ_ONLY for result in results):
        _renew()
    for queued, result in zip(batch, results, strict=True):
        queued.answer(_batch_result(result))


class _AppendQueue:
    """One queue per process and one batch in flight: whatever queues meanwhile goes into the
    next batch, so the writers of a process share one commit and its WAL flush."""

    def __init__(self) -> None:
        self.ready = threading.Condition()
        self.waiting: list[_Queued] = []
        self.owner: int | None = None  # the process whose drain thread runs (a fork starts its own)

    def enqueue(self, item: dict) -> BaseException | None:
        queued = _Queued(item)
        with self.ready:
            if self.owner != os.getpid():
                self.owner = os.getpid()
                self.waiting = []
                threading.Thread(target=self._drain, name="eventstore-append", daemon=True).start()
            self.waiting.append(queued)
            self.ready.notify()
        if queued.done.wait(max(0.0, queued.deadline - time.monotonic())):
            return queued.error
        with self.ready:
            if queued in self.waiting:  # it is never sent; one that was sent may still be stored
                self.waiting.remove(queued)
        return ReadTimeout(f"an append: the event store gave no answer within {WRITE_DEADLINE_MS} ms")

    def _drain(self) -> None:
        while True:
            with self.ready:
                while not self.waiting:
                    self.ready.wait()
                batch, self.waiting = self.waiting[:APPEND_BATCH], self.waiting[APPEND_BATCH:]
            try:
                _append_batch(batch)
            except BaseException as error:  # never leave a writer waiting
                for queued in batch:
                    if not queued.done.is_set():
                        queued.answer(error)


_APPENDS = _AppendQueue()


def append(subject: str, events: list[DomainEvent], preconditions: list, causation: str | None = None,
           correlation: str | None = None) -> None:
    """Append a command's events under its subject when every precondition holds, through the
    shared queue (group commit)."""
    rows = [{"type": e.type, "payload": payload} for e, payload in zip(events, written(events), strict=True)]
    with otel.write_events("postgresql", [len(json.dumps(row).encode()) for row in rows]):
        _append(subject, rows, preconditions, causation, correlation or otel.correlation_id() or ulid())


def _append(subject: str, rows: list[dict], preconditions: list, causation: str | None, correlation: str) -> None:
    """One round trip that may carry other appends: lock, preconditions, inserts and notify run in the database."""
    heads = [p for p in preconditions if isinstance(p, Precondition)]
    unchanged = next((p for p in preconditions if isinstance(p, Unchanged)), None)
    error = _APPENDS.enqueue({
        "subjects": [h.subject for h in heads], "heads": [h.head for h in heads], "subject": subject,
        "events": rows, "source": SOURCE, "correlation": correlation, "causation": causation,
        **({} if unchanged is None else {"unchanged": unchanged.clauses, "position": unchanged.position}),
    })
    if error is not None:
        raise error


def query(clauses: list[dict]) -> list[tuple[str, dict]]:
    """The (type, payload) of every event one of the clauses selects, oldest first; containment, so the GIN
    index of the payload serves it."""
    where = " OR ".join("(type = %s AND payload @> %s)" for _ in clauses)
    params = [value for clause in clauses for value in (clause["type"], Jsonb(clause["data"]))]
    return [(kind, payload if isinstance(payload, dict) else {}) for kind, payload in
            _execute(f"SELECT type, payload FROM eventstore WHERE {where} ORDER BY id", params)]


def head() -> int | None:
    """The id of the newest event in the store, None when it is empty (0007 §5)."""
    return _execute("SELECT MAX(id) FROM eventstore")[0][0]


def newest(types: frozenset | None = None) -> int | None:
    """The position a feed reaches with what is stored now; it passes over the events it does not take."""
    return _execute_feed("SELECT MAX(id) FROM eventstore")[0][0]


def hash_at(position: int) -> str | None:
    """The hash of the event at a position, None when there is none."""
    rows = _execute_feed("SELECT hash FROM eventstore WHERE id = %s", (position,))
    return rows[0][0] if rows else None


@dataclass(frozen=True)
class _Page:
    """The next events of a feed, each with its size, and the head of the store they were read up to."""

    head: int
    head_hash: str | None
    events: list[tuple[StoreEvent, int]]

    @property
    def is_last(self) -> bool:
        return len(self.events) < FEED_PAGE and sum(size for _, size in self.events) < FEED_PAGE_BYTES


def _after(position: int, types: list | None) -> _Page:
    """Every id up to the head is committed, since appends draw them under the lock. The ids in one scan,
    then one size after the other: the payloads behind the end of the page are never read."""
    of_types, params = ("", []) if types is None else ("AND type = ANY(%s)", [types])
    columns = ", ".join("e." + name for name in _COLUMNS.split(", "))
    rows = _execute_feed(f"""
        WITH RECURSIVE head AS (
            SELECT COALESCE(MAX(id), 0) AS id, (SELECT hash FROM eventstore ORDER BY id DESC LIMIT 1) AS hash FROM eventstore
        ), ids AS MATERIALIZED (
            SELECT id, row_number() OVER (ORDER BY id) AS n FROM (
                SELECT id FROM eventstore WHERE id > %s AND id <= (SELECT id FROM head) {of_types}
                ORDER BY id LIMIT {FEED_PAGE}
            ) next
        ), page AS (
            SELECT 0::bigint AS id, 0::bigint AS n, 0::bigint AS bytes, 0::bigint AS total
            UNION ALL
            SELECT ids.id, ids.n, size.bytes, page.total + size.bytes
            FROM page JOIN ids ON ids.n = page.n + 1 CROSS JOIN LATERAL (
                SELECT octet_length(payload::text)::bigint AS bytes FROM eventstore WHERE eventstore.id = ids.id
            ) size
            WHERE page.total < {FEED_PAGE_BYTES}
        )
        SELECT (SELECT id FROM head), (SELECT hash FROM head), page.n, page.bytes, {columns}
        FROM page LEFT JOIN eventstore e ON e.id = page.id AND page.n > 0
        ORDER BY page.n""", (position, *params))
    return _Page(rows[0][0], rows[0][1], [(_event(row[4:]), row[3]) for row in rows[1:]])


def listen(ring) -> None:
    """Calls `ring` at every append, and whenever one may have been missed; never ends."""
    while True:
        try:
            with psycopg.connect(conninfo(), autocommit=True) as connection:
                connection.execute(f"LISTEN {CHANNEL}")
                ring()  # anything appended while no one listened
                for _ in connection.notifies():
                    ring()
        except Exception as error:  # the feeds poll meanwhile; the listener reconnects
            log.warning("event store listener reconnects (%s: %s)", type(error).__name__, error)
            time.sleep(1)


class _Wake:
    """One LISTEN connection per worker: every append's notification wakes every feed at once."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.waiters: list = []
        self.thread = None
        self.rung = 0  # a notification that lands while a page is read is never slept through
        self.bell: int | None = None  # the end of a pipe: another process listens and writes into it

    def _listen(self) -> None:
        if self.bell is None:
            listen(self._ring)
        while os.read(self.bell, 4096):
            self._ring()

    def _ring(self) -> None:
        with self.lock:
            self.rung += 1
            waiters, self.waiters = self.waiters, []
        for loop, woken in waiters:
            loop.call_soon_threadsafe(woken.set)

    async def wait(self, timeout: float, seen: int) -> None:
        with self.lock:
            if self.rung != seen:
                return
            if self.thread is None:
                self.thread = threading.Thread(target=self._listen, name="eventstore-listen", daemon=True)
                self.thread.start()
            woken = asyncio.Event()
            self.waiters.append((asyncio.get_running_loop(), woken))
            mine = self.waiters[-1]
        try:
            await asyncio.wait_for(woken.wait(), timeout)
        except TimeoutError:
            pass
        finally:
            with self.lock, contextlib.suppress(ValueError):
                self.waiters.remove(mine)


_WAKE = _Wake()


def rung_by(bell: int) -> None:
    _WAKE.bell = bell


async def observe(after: int | None, types: set | None = None):
    """Every event after `after` (None or -1: from the first), then the new ones as they
    come, as FeedItems: CONNECTED after the first read that went through, then `Fed` per event; ends
    only by an error. With `types`, only events of those types are read."""
    position = after if after is not None and after >= 0 else 0
    wanted = sorted(types) if types is not None else None
    connected = False
    while True:
        seen = _WAKE.rung
        try:
            page = await asyncio.wait_for(asyncio.to_thread(_after, position, wanted), READ_DEADLINE_MS / 1000)
        except TimeoutError:
            raise ReadTimeout(f"feed read after {position}: no answer within {READ_DEADLINE_MS} ms") from None
        if page.head < position:  # a restore may be over between two pages, without a call that failed
            raise Misconfigured(f"{OTHER_STORE}: the feed is at {position}, and the newest event is {page.head}")
        if not connected:
            connected = True
            yield CONNECTED
        for event, size in page.events:
            position = event.position
            yield Fed(position, event, event.hash, size)
        if page.is_last:
            if page.head > position:
                position = page.head
                yield Fed(position, None, page.head_hash)
            await _WAKE.wait(POLL_INTERVAL_MS / 1000, seen)


def recent(count: int) -> list[StoreEvent]:
    """The newest `count` events, newest first: the dev window's slice (1003)."""
    return [_event(row) for row in _execute(f"SELECT {_COLUMNS} FROM eventstore ORDER BY id DESC LIMIT %s", (count,))]


def probe() -> None:
    """A real authenticated call on the event table: raises on a wrong password, database or host."""
    _execute("SELECT 1 FROM eventstore LIMIT 1")


def verify() -> dict:
    """Computes the chain again from its first row of version 1 on; the rows of older releases before it
    are counted. It reads in pages up to the head at its start: one long read would hold up a schema
    change, and that all appends."""
    newest = head()
    after, before, sealed = 0, None, False
    broken, checked, unchecked = None, 0, 0
    while True:
        rows, last, hash_, broken_at, chained = _execute(
            VERIFY, {"after": after, "head": newest or 0, "before": before, "sealed": sealed})[0]
        checked += chained
        unchecked += rows - chained
        broken = broken_at if broken is None else broken
        if rows < VERIFY_PAGE:
            return {"intact": broken is None, "brokenAt": None if broken is None else str(broken), "checked": checked,
                    "unchecked": unchecked}
        after, before, sealed = last, hash_, checked > 0


def unresolvable(error: BaseException) -> bool:
    """A host name the resolver does not know (libpq reports it without a SQLSTATE)."""
    text = str(error)
    return isinstance(error, psycopg.OperationalError) and error.sqlstate is None and (
        "could not translate host name" in text or "failed to resolve host" in text)


def configuration(error: BaseException) -> bool:
    """The server refused this app's settings: credentials, the database, the event table."""
    if isinstance(error, SchemaMismatch):
        return True
    if not isinstance(error, psycopg.Error):
        return False
    state = error.sqlstate
    if state is not None:
        return _CONFIGURATION.fullmatch(state) is not None
    return isinstance(error, psycopg.OperationalError) and _configuration(error)


def classify(error: BaseException) -> str | None:
    """"transient", "fatal" or None (not a store answer) for one link of an error's cause chain."""
    if isinstance(error, PreconditionFailed):
        return "transient"  # a lost race: the write decides again
    if isinstance(error, EventRefused):
        return "fatal"
    if isinstance(error, ReadTimeout):
        return "transient"
    if not isinstance(error, psycopg.Error):
        return None
    if configuration(error):
        return "fatal"
    state = error.sqlstate
    if state is not None:
        return "transient" if _TRANSIENT.fullmatch(state) else "fatal"
    if _tls(error):
        return "fatal"
    # no SQLSTATE: the connection failed or broke (a DNS blip after boot shows degraded after 5 minutes)
    return "transient" if isinstance(error, psycopg.OperationalError) else "fatal"


def _tls(error: psycopg.Error) -> bool:
    """A TLS failure libpq reports as text only. A broken connection is none: "SSL SYSCALL error", or an unexpected end."""
    text = str(error)
    return ("SSL error" in text and "unexpected eof" not in text) or "certificate" in text or "server does not support SSL" in text


# FATAL answers a later connection gets past: the server starts, stops or is full
_PASSING = ("the database system is starting up", "the database system is shutting down",
            "the database system is in recovery mode", "too many clients", "remaining connection slots",
            "terminating connection")


def _configuration(error: psycopg.OperationalError) -> bool:
    """A connection the server refused for this app's settings (password, role, database):
    libpq passes the server's FATAL answer on as text only, without its SQLSTATE."""
    text = str(error)
    return "FATAL:" in text and not any(passing in text for passing in _PASSING)
'''

PG_GUARD = '''

def guard(instances: list, judge) -> Unchanged:
    """0007 section 5: judge the events of all instances as of a read position; the append checks under its lock
    that none of them came after it."""
    clauses: list[dict] = []
    for clause in [{"type": c.type, "data": c.data} for found in instances for c in found.clauses]:
        if clause not in clauses:
            clauses.append(clause)
    position = head() or 0
    judge(query(clauses))
    return Unchanged(clauses, position)
'''

POSTGRES = {
    "name": "django-eventsourcing-postgres",
    "slug": "python-postgres",
    "module_store": "postgresql",
    "kind": "PostgreSQL",
    "description": "Django + PostgreSQL event store + MongoDB read models (CQRS, event-sourced, api and worker roles).",
    "store_source": PG_STORE,
    "guard_source": PG_GUARD,
    "requirements": "psycopg[binary]>=3.2,<4\n",
    "env": {"DB_HOST": "eventstore", "DB_PORT": '"5432"', "DB_NAME": "app", "DB_USER": "app", "DB_PASSWORD": '"${POSTGRES_PASSWORD:-}"'},
    "secret": ("POSTGRES_PASSWORD", "DB_PASSWORD", "app"),
    "env_example": "DB_HOST=127.0.0.1\nDB_PORT=5433\nDB_NAME=app\nDB_USER=app\nDB_PASSWORD=app\n",
    "host_ports": "eventstore 5433 and readstore 27018",
    "service": '''  eventstore:
    image: postgres:16-alpine
    # every web thread keeps its connection: room for the web workers' threads
    command: ["postgres", "-c", "max_connections=500"]
    environment:
      POSTGRES_USER: app
      POSTGRES_PASSWORD: "${POSTGRES_PASSWORD:-}"
      POSTGRES_DB: app
    secrets: [eventstore]
    volumes:
      - eventstore-data:/var/lib/postgresql/data
    healthcheck:
      # over TCP: the init-time server answers on the socket only, then restarts
      test: ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U app -d app"]
      # every second while it starts, every 30 s once it answers (Docker Engine 25 or later)
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 120s
      start_interval: 1s
    restart: unless-stopped
''',
    "local_service": '''    environment:
      POSTGRES_PASSWORD: app
    ports:
      - "127.0.0.1:5433:5432"
''',
    "readme": [
        "- **Event store**: **PostgreSQL** (`shared/store.py`): one `eventstore` table, hash-chained",
        "  (`python manage.py ops verify`), appended by `eventstore_append_v1` under advisory",
        "  lock 4711, so ids commit in order; every append notifies the channel `eventstore`.",
        "  A create expects the subject's playhead 0, a mutate the playhead it decided on, a",
        "  boundary write is judged inside the append's transaction under the lock.",
    ],
}

STORES = {"esdb": ESDB, "postgres": POSTGRES}
