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

_TIME = re.compile(r"^(\\d{4}-\\d\\d-\\d\\dT\\d\\d:\\d\\d:\\d\\d)(?:\\.(\\d+))?([Zz]|[+-]\\d\\d:\\d\\d)?$")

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
    time: dt.datetime
    source: str = ""
    causation_id: str | None = None
    hash: str | None = None
    correlation_id: str | None = None
    playhead: int | None = None


@dataclass(frozen=True)
class Connected:
    """A feed item: the feed's read went through (also each sign of life of an idle feed)."""


@dataclass(frozen=True)
class Fed:
    """A feed item: the event at `position`; its payload is decoded by the subscription (D7)."""

    position: int
    event: StoreEvent


# what a store's `observe` yields (blueprint FeedItem: connected / {position, event})
FeedItem = Connected | Fed
CONNECTED = Connected()


# event type -> {payload key: shape}: a JSON type, or with `items` / `properties` for the declared
# items of an array and properties of an object
SHAPES = %(shapes)s
_FITS = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


class UndecodableEvent(ValueError):
    """An event of a handled type whose payload does not have its declared shape: a failed
    attempt, never applied or passed over (1002 §15)."""


def mismatch_of(shape, value, where: str, item: bool = False) -> str | None:
    """Where `value` breaks `shape` (a JSON type, or a dict with the `items` of an array or the
    `properties` of an object), None when it fits. A field may be null, an array item not;
    an object keeps keys it does not declare."""
    if value is None:
        return f"{where} is null" if item else None
    kind = shape if isinstance(shape, str) else shape["type"]
    if kind in _FITS and not _FITS[kind](value):
        return f"{where} is not of type {kind}"
    if isinstance(shape, dict):
        if "items" in shape:
            for index, each in enumerate(value):
                found = mismatch_of(shape["items"], each, f"{where}[{index}]", item=True)
                if found:
                    return found
        for name, inner in shape.get("properties", {}).items():
            found = mismatch_of(inner, value.get(name), f"{where}.{name}")
            if found:
                return found
    return None


def mismatch(type_: str, data) -> str | None:
    """Where a payload breaks the declared schema of its event type, None when it fits."""
    if not isinstance(data, dict):
        return "the payload is no object"
    for name, shape in SHAPES.get(type_, {}).items():
        found = mismatch_of(shape, data.get(name), name)
        if found:
            return found
    return None


def decoded(event: StoreEvent) -> dict:
    """The payload of an event a handler takes; raises when it breaks its declared schema."""
    found = mismatch(event.type, event.data)
    if found:
        raise UndecodableEvent(f"event {event.id} ({event.type}): {found}")
    return event.data


def written(events: list) -> None:
    """Refuse a write whose payload the app's own readers would refuse (1002 §15)."""
    from shared.errors import EventSchemaMismatch

    for event in events:
        found = mismatch(event.type, event.data)
        if found:
            raise EventSchemaMismatch(event.type, found)


def unwrap(data) -> tuple[object, dict]:
    """The payload and the meta of the family envelope `{ payload, nimbusMeta }`; an event
    written by another app counts whole as payload."""
    if isinstance(data, dict) and "payload" in data and "nimbusMeta" in data:
        meta = data["nimbusMeta"]
        return data["payload"], meta if isinstance(meta, dict) else {}
    return data, {}


def parse_time(value) -> dt.datetime:
    """An RFC 3339 time with up to nanoseconds, with or without a fraction."""
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    found = _TIME.match(str(value).strip())
    if found is None:
        raise ValueError(f"not an RFC 3339 time: {value!r}")
    stamp, fraction, zone = found.groups()
    zone = "+00:00" if zone in (None, "Z", "z") else zone
    return dt.datetime.fromisoformat(f"{stamp}.{(fraction or '').ljust(6, '0')[:6]}{zone}")
'''

# --------------------------------------------------------------------------- EventSourcingDB

ESDB_STORE = '''"""The event store port on EventSourcingDB (proposal 1001 M1, and the M15 `guard`).

Events go out in the family's shared envelope `data = { payload, nimbusMeta }` with the
CloudEvents type `<domain>.<aggregate>.<event>` and the subject `/<aggregate>/<id>`, so a
store written by any generator of the family stays interchangeable. The store's answers are
read here, by status and by the kind its text names (`state conflict`, `schema conflict`),
never by a substring of a whole response.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import os
import re
import socket
import threading
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlsplit
from uuid import uuid4

from eventsourcingdb import Client, ConnectionStalledError
from opentelemetry import propagate

from shared import otel
from shared.events import CONNECTED, SOURCE, DomainEvent, Fed, StoreEvent, parse_time, unwrap, written

KIND = "EventSourcingDB"
# The store's subject form: a subject outside it cannot hold events.
_SUBJECT = re.compile(r"^(/[A-Za-z0-9_-]+)*/?$")
_FAILED_AT = re.compile(r"/preconditions/(\\d+)")


class FailureKind(StrEnum):
    UNREACHABLE = "unreachable"
    MISCONFIGURED = "misconfigured"
    CONFLICT = "conflict"
    REFUSED = "refused"


class StoreFailure(RuntimeError):
    """An answer of the store that is not a success: its HTTP status, the reason its text names
    (`state conflict`, `schema conflict`) and its kind."""

    def __init__(self, status: int | None, text: str, what: str) -> None:
        self.status = status
        self.text = text.strip()
        self.reason = self.text.split(":", 1)[0].strip().lower() if ":" in self.text else ""
        self.kind = (FailureKind.MISCONFIGURED if status in (401, 403)
                     else FailureKind.CONFLICT if status == 409 and self.reason == "state conflict"
                     else FailureKind.UNREACHABLE if status is not None and (status >= 500 or status == 429)
                     else FailureKind.REFUSED)
        super().__init__(f"{what}: {status} {self.text}" if status is not None else f"{what}: {self.text}")


class PreconditionFailed(StoreFailure):
    """A precondition of the append no longer held (a lost race); `which` is its index."""

    def __init__(self, status: int | None, text: str, what: str) -> None:
        super().__init__(status, text, what)
        found = _FAILED_AT.search(self.text)
        self.which = int(found.group(1)) if found else None


class EventRefused(StoreFailure):
    """The store refused an event itself (its schema): final, never a lost race."""


class StreamEnded(ConnectionError):
    """The store ended a feed (a clean end, a restart, `server-shutting-down`): reconnect."""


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



def client() -> Client:
    return Client(_url(), os.environ.get("ESDB_API_TOKEN", "dev-insecure-token-do-not-use-in-production"),
                  stall_timeout=STALL_MS / 1000)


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


def _refusal(status: int, text: str, what: str) -> StoreFailure:
    error = StoreFailure(status, text, what)
    if status == 409 and error.reason == "state conflict":
        return PreconditionFailed(status, text, what)
    if status == 409 and error.reason == "schema conflict":
        return EventRefused(status, text, what)
    return error


async def _post(connection, path: str, body: dict, what: str) -> str:
    response = await connection.http_client.post(path=path, request_body=json.dumps(body))
    async with response:
        text = bytes.decode(await response.read(), encoding="utf-8")
        status = int(response.status_code)
        if status != 200:
            raise _refusal(status, text, what)
        return text


async def _lines(connection, path: str, body: dict, what: str, beats: bool = False):
    """The NDJSON messages of a stream; an `error` message raises. With `beats`, the opened
    stream and each heartbeat come as `{"type": "heartbeat"}`, else heartbeats are skipped."""
    response = await connection.http_client.post(path=path, request_body=json.dumps(body), is_stream=True)
    async with response:
        status = int(response.status_code)
        if status != 200:
            raise _refusal(status, bytes.decode(await response.read(), encoding="utf-8"), what)
        if beats:
            yield {"type": "heartbeat"}
        async for line in response.read_lines(ConnectionStalledError):
            if not line.strip():
                continue
            message = json.loads(line)
            kind = message.get("type")
            if kind == "heartbeat":
                if beats:
                    yield message
                continue
            if kind == "error":
                error = str((message.get("payload") or {}).get("error", "unknown error"))
                if "shutting-down" in error or "shutting down" in error:
                    raise StreamEnded(f"{what}: {error}")
                raise StoreFailure(None, error, what)
            yield message


def _event(raw: dict) -> StoreEvent:
    payload, meta = unwrap(raw.get("data"))
    causation, correlation = meta.get("causationid"), meta.get("correlationid")
    return StoreEvent(
        id=str(raw["id"]), position=int(raw["id"]), type=str(raw["type"]), subject=str(raw.get("subject", "")),
        data=payload, time=parse_time(raw["time"]), source=str(raw.get("source", "")),
        hash=raw["hash"] if isinstance(raw.get("hash"), str) else None,
        causation_id=causation if isinstance(causation, str) else None,
        correlation_id=correlation if isinstance(correlation, str) else None,
    )


def load(subject: str) -> Loaded:
    """The subject's events (oldest first), the id of its newest one, and the reactions that wrote them."""

    async def _read(connection) -> Loaded:
        loaded = Loaded()
        body = {"subject": subject, "options": {"recursive": False}}
        async for message in _lines(connection, "/api/v1/read-events", body, "read"):
            if message.get("type") != "event":
                continue
            event = _event(message["payload"])
            loaded.events.append(DomainEvent(event.type, event.data if isinstance(event.data, dict) else {}, event.causation_id))
            loaded.version = event.id
            if event.causation_id:
                loaded.causations.append(event.causation_id)
        return loaded

    if _SUBJECT.match(subject) is None:  # the store refuses the malformed subject: it holds nothing
        return Loaded()
    try:
        return _run(_read)
    except StoreFailure as error:
        if error.status == 400:  # a subject the store refuses on its own rules holds nothing either
            return Loaded()
        raise


def append(subject: str, events: list[DomainEvent], preconditions: list, causation: str | None = None,
           correlation: str | None = None) -> None:
    """Append a command's events under its subject when every precondition holds."""
    if _SUBJECT.match(subject) is None:  # a subject the store cannot hold: refused as an id
        from shared.errors import InvalidId
        raise InvalidId(subject.rsplit("/", 1)[-1])
    written(events)
    meta = {"correlationid": correlation or otel.correlation_id() or str(uuid4())}
    if causation is not None:  # a reaction handled again finds its event by this
        meta["causationid"] = causation
    candidates = [{"source": SOURCE, "subject": subject, "type": e.type, "data": {"payload": e.data, "nimbusMeta": meta}}
                  for e in events]
    with otel.write_events("eventsourcingdb", [len(json.dumps(c).encode()) for c in candidates]):
        carrier: dict[str, str] = {}
        propagate.inject(carrier)
        traced = {k: carrier[k] for k in ("traceparent", "tracestate") if k in carrier}
        body = {"events": [c | traced for c in candidates],
                "preconditions": [{"type": p.type, "payload": p.payload} for p in preconditions]}

        async def _append(connection) -> None:
            await _post(connection, "/api/v1/write-events", body, "append")

        _run(_append)


def head() -> int:
    """The id of the newest event in the store, -1 when it is empty (0007 §5)."""

    async def _head(connection) -> int:
        body = {"subject": "/", "options": {"recursive": True, "order": "antichronological"}}
        async for message in _lines(connection, "/api/v1/read-events", body, "head"):
            if message.get("type") == "event":
                return int(message["payload"]["id"])
        return -1

    return _run(_head)


def query(selector: str) -> list[tuple[int, str, object]]:
    """The (id, type, payload) of every event an EventQL condition selects, oldest first."""

    async def _query(connection) -> list[tuple[int, str, object]]:
        rows = []
        body = {"query": f"FROM e IN events WHERE {selector} PROJECT INTO e"}
        async for message in _lines(connection, "/api/v1/run-eventql-query", body, "query"):
            if message.get("type") == "row":
                row = message["payload"]
                rows.append((int(row["id"]), str(row["type"]), unwrap(row.get("data"))[0]))
        return sorted(rows)

    return _run(_query)


def guard(boundary: dict, keys: dict, judge, selector: str) -> Precondition:
    """0007 §5: judge the instance's events (its EventQL `selector`) at the read position now, and
    bind the append to no event of the instance arriving after it (the cast stays outside
    parentheses, so it stays cheap)."""
    position = head()
    judge([(kind, payload) for _, kind, payload in query(selector)])
    return Precondition("isEventQlQueryTrue", {
        "query": f"FROM e IN events WHERE e.id AS INT > {position} AND {selector} PROJECT INTO COUNT() == 0"})


async def observe(after: int | None, types: set | None = None):
    """Every event after `after` (None or -1: from the first), then the new ones as they come,
    as FeedItems: `Fed` per event, CONNECTED for each sign of life of the stream. Ends only by an error; a stream the store
    closes raises StreamEnded, so the caller reconnects. The store observes every type, so
    `types` is a hint only: the caller passes over the others."""
    options: dict = {"recursive": True}
    if after is not None and after >= 0:
        options["lowerBound"] = {"id": str(after), "type": "exclusive"}
    async with client() as connection:
        body = {"subject": "/", "options": options}
        async for message in _lines(connection, "/api/v1/observe-events", body, "observe", beats=True):
            if message.get("type") == "event":
                event = _event(message["payload"])
                yield Fed(event.position, event)
            elif message.get("type") == "heartbeat":
                yield CONNECTED
    raise StreamEnded("observe: the store ended the stream")


def recent(count: int) -> list[StoreEvent]:
    """The newest `count` events, newest first: the dev window's slice (0004)."""

    async def _read(connection) -> list[StoreEvent]:
        found = []
        body = {"subject": "/", "options": {"recursive": True, "order": "antichronological"}}
        async for message in _lines(connection, "/api/v1/read-events", body, "recent"):
            if message.get("type") == "event":
                found.append(_event(message["payload"]))
                if len(found) >= count:
                    break
        return found

    return _run(_read)


def prepare() -> None:
    """Nothing to create: EventSourcingDB keeps its events without a schema."""


def hosts() -> list[str]:
    """The host names the store is reached by, for the boot check."""
    return [h for h in [urlsplit(_url()).hostname] if h]


TOKEN_VERIFIED = "io.eventsourcingdb.api.api-token-verified"


def probe() -> None:
    """A real authenticated call: the store is known by its token answer (never by a header), so a
    refused token or a stranger answering 2xx is a configuration error; silence past STALL_MS is not."""

    async def _verify(connection) -> str:
        return await _post(connection, "/api/v1/verify-api-token", {}, "verify the API token")

    text = _run(_verify)
    try:
        answer = json.loads(text)
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or answer.get("type") != TOKEN_VERIFIED:
        from shared.subscriptions import Misconfigured
        raise Misconfigured(f"{_url()} is not an EventSourcingDB: its token answer is {text[:200]!r}")


def unresolvable(error: BaseException) -> bool:
    """A host name the resolver does not know."""
    return isinstance(error, socket.gaierror) or type(error).__name__ == "ClientConnectorDNSError"


def configuration(error: BaseException) -> bool:
    """The store refused this app's token: never transient."""
    return isinstance(error, StoreFailure) and error.status in (401, 403)


def classify(error: BaseException) -> str | None:
    """"transient", "fatal" or None (not a store answer) for one link of an error's cause chain."""
    if isinstance(error, StreamEnded):
        return "transient"
    if isinstance(error, StoreFailure):
        # a lost race (the write decides again) or a store that cannot answer now; a wrong token is fatal
        return "transient" if error.kind in (FailureKind.CONFLICT, FailureKind.UNREACHABLE) else "fatal"
    if unresolvable(error):
        return "transient"  # after boot a DNS blip; GET /health shows it degraded after 5 minutes
    names = {cls.__name__ for cls in type(error).__mro__}
    if names & {"ClientConnectionError", "ClientPayloadError", "ConnectionStalledError", "ServerDisconnectedError"}:
        return "transient"
    return None
'''

ESDB = {
    "name": "django-eventsourcingdb",
    "slug": "python-esdb",
    "kind": "EventSourcingDB",
    "module_store": "eventsourcingdb",
    "description": "Django + EventSourcingDB event store + MongoDB read models (CQRS, event-sourced, api and worker roles).",
    "store_source": ESDB_STORE,
    "requirements": "eventsourcingdb>=1.11,<2\n",
    "env": {"ESDB_URL": '"http://eventstore:3000"', "ESDB_API_TOKEN": "dev-insecure-token-do-not-use-in-production"},
    "env_example": "ESDB_URL=http://127.0.0.1:3000\nESDB_API_TOKEN=dev-insecure-token-do-not-use-in-production\n",
    "host_ports": "eventstore 3000 and readstore 27018",
    "service": '''  eventstore:
    image: thenativeweb/eventsourcingdb:1.3.0
    # the events live in a volume: a restarted store still holds what the cursors point at
    command:
      - run
      - --api-token=dev-insecure-token-do-not-use-in-production
      - --data-directory=/var/lib/esdb
      - --http-enabled
      - --https-enabled=false
      - --with-ui
    ports:
      - "3000:3000"
    volumes:
      - eventstore-data:/var/lib/esdb
    healthcheck:
      test: ["CMD", "eventsourcingdb", "diagnostics", "--url", "http://localhost:3000", "--api-token", "dev-insecure-token-do-not-use-in-production"]
      # every second while it starts, every 30 s once it answers (Docker Engine 25 or later)
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 120s
      start_interval: 1s
    restart: unless-stopped
''',
    "readme": [
        "- **Event store**: **EventSourcingDB** (`shared/store.py`): a create appends with",
        "  `isSubjectPristine`, a mutate with `isSubjectOnEventId` on the event it decided on,",
        "  a boundary write with a bounded EventQL precondition. A `409` is read by the kind",
        "  its text names: `state conflict` is a lost race, `schema conflict` a refused event.",
    ],
}

# --------------------------------------------------------------------------- PostgreSQL

PG_STORE = '''"""The event store port on PostgreSQL (proposal 1001 M1, and the M15 `guard`).

One `eventstore` table: `id` is the global order, `playhead` the per-subject version that a
unique constraint guards, and `causation_id` the reaction that wrote the event. Every append
runs `eventstore_append` under advisory lock 4711, so ids commit in order (a feed reading
`id > cursor` never skips a late commit) and a boundary check sees every committed event.
Each event is hash-chained to its predecessor; `manage.py eventstore_verify` audits the chain.
An append notifies the channel `eventstore`, which wakes the feeds at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import threading
from dataclasses import dataclass, field
from enum import StrEnum
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from shared import otel
from shared.events import CONNECTED, SOURCE, DomainEvent, Fed, StoreEvent, written

KIND = "PostgreSQL"
APPEND_LOCK = 4711
SCHEMA_LOCK = 4712
CHANNEL = "eventstore"
FEED_PAGE = 100
POLL_INTERVAL_MS = 2000  # a feed waits this long for a notification before it reads again
# a feed page read without an answer this long is an outage: the store kept the connection and
# went silent, or every pooled connection hangs on one
READ_DEADLINE_MS = 10_000
PG_CONNECT_TIMEOUT_MS = 5000  # below READ_DEADLINE_MS, so a refused login surfaces as itself
# an append may wait behind a busy batch; a store that never answers still frees the writer as transient
WRITE_DEADLINE_MS = 20_000
_COLUMNS = "id, subject, playhead, type, correlation_id, causation_id, payload, recorded_on, source, hash"
# SQLSTATEs a later attempt gets past: class 08 (connection) but 08P01 (protocol violation), 40001 and
# 40P01 (serialization, deadlock), 57P01 to 57P03 (the server shuts down or still starts), 53300 (too many
# connections)
_TRANSIENT = frozenset({"40001", "40P01", "57P01", "57P02", "57P03", "53300"})
# a configuration error: authorization (28), no such database (3D000), no such table (42P01), and a
# schema the app cannot create because other objects hold its names (42P07, 42710)
_CONFIGURATION = frozenset({"3D000", "42P01", "42P07", "42710"})
_PRECONDITION = "ES409"

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE TABLE IF NOT EXISTS eventstore (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject          TEXT        NOT NULL,
    playhead         BIGINT      NOT NULL,
    type             TEXT        NOT NULL,
    source           TEXT        NOT NULL,
    correlation_id   TEXT        NOT NULL,
    causation_id     TEXT,
    payload          JSONB       NOT NULL,
    recorded_on      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    predecessor_hash TEXT        NOT NULL DEFAULT '',
    hash             TEXT        NOT NULL DEFAULT '',
    CONSTRAINT eventstore_subject_playhead UNIQUE (subject, playhead)
);
CREATE INDEX IF NOT EXISTS eventstore_type_id ON eventstore (type, id);
CREATE INDEX IF NOT EXISTS eventstore_payload ON eventstore USING gin (payload jsonb_path_ops);
CREATE OR REPLACE FUNCTION eventstore_hash_chain() RETURNS trigger AS $$
BEGIN
    SELECT hash INTO NEW.predecessor_hash FROM eventstore ORDER BY id DESC LIMIT 1;
    NEW.predecessor_hash := COALESCE(NEW.predecessor_hash, repeat('0', 64));
    NEW.hash := encode(digest(jsonb_build_array(
        NEW.predecessor_hash, NEW.id, NEW.subject, NEW.playhead, NEW.type, NEW.source,
        NEW.correlation_id, NEW.causation_id, NEW.payload
    )::text, 'sha256'), 'hex');
    RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE OR REPLACE TRIGGER eventstore_hash_chain
    BEFORE INSERT ON eventstore
    FOR EACH ROW EXECUTE FUNCTION eventstore_hash_chain();
CREATE OR REPLACE FUNCTION eventstore_append(
    p_lock BIGINT, p_subjects TEXT[], p_heads BIGINT[], p_subject TEXT, p_events JSONB,
    p_source TEXT, p_correlation TEXT, p_causation TEXT
) RETURNS VOID LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    head BIGINT;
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
    SELECT COALESCE(MAX(playhead), 0) INTO head FROM eventstore WHERE subject = p_subject;
    INSERT INTO eventstore (subject, playhead, type, source, correlation_id, causation_id, payload)
        SELECT p_subject, head + e.n, e.event ->> 'type', p_source, p_correlation, p_causation, e.event -> 'payload'
        FROM jsonb_array_elements(p_events) WITH ORDINALITY AS e(event, n)
        ORDER BY e.n;
    PERFORM pg_notify('eventstore', p_subject);
END $$;
CREATE OR REPLACE FUNCTION eventstore_append_batch(
    p_items JSONB, p_lock BIGINT
) RETURNS JSONB LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    item JSONB;
    results JSONB := '[]'::jsonb;
    detail TEXT;
BEGIN
    -- one commit for the whole batch, one answer per append: a failed item is reported,
    -- never refused for the others (a subtransaction per item)
    PERFORM pg_advisory_xact_lock(p_lock);
    FOR item IN SELECT * FROM jsonb_array_elements(p_items) LOOP
        BEGIN
            PERFORM eventstore_append(
                p_lock,
                ARRAY(SELECT jsonb_array_elements_text(item->'subjects')),
                ARRAY(SELECT jsonb_array_elements_text(item->'heads')::bigint),
                item->>'subject', item->'events', item->>'source', item->>'correlation', item->>'causation');
            results := results || jsonb_build_array(NULL::jsonb);
        EXCEPTION WHEN OTHERS THEN
            GET STACKED DIAGNOSTICS detail = PG_EXCEPTION_DETAIL;
            results := results || jsonb_build_array(jsonb_build_object(
                'state', SQLSTATE, 'message', SQLERRM, 'detail', detail));
        END;
    END LOOP;
    RETURN results;
END $$;
"""

VERIFY = """
SELECT min(id) FROM (
    SELECT id, hash,
        hash <> encode(digest(jsonb_build_array(
            predecessor_hash, id, subject, playhead, type, source, correlation_id, causation_id, payload
        )::text, 'sha256'), 'hex') AS bad_hash,
        predecessor_hash <> COALESCE(lag(hash) OVER (ORDER BY id), repeat('0', 64)) AS bad_link
    FROM eventstore
) checked
WHERE bad_hash OR bad_link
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
def _within(connection, seconds: float, what: str):
    """Bound one statement or transaction on `connection`: past the deadline its socket is shut,
    so a store that keeps the connection and stays silent fails the caller instead of holding it."""
    expired = threading.Event()

    def cut() -> None:
        expired.set()
        with contextlib.suppress(OSError), socket.socket(fileno=os.dup(connection.pgconn.socket)) as link:
            link.shutdown(socket.SHUT_RDWR)

    timer = threading.Timer(seconds, cut)
    timer.daemon = True
    timer.start()
    try:
        yield
    except psycopg.Error as error:
        if expired.is_set():
            raise ReadTimeout(f"{what}: the event store gave no answer within {seconds:.0f} s") from error
        raise
    finally:
        timer.cancel()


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
class _Guarded:
    consults: list  # (type, payload containment or None) per consulted event
    judge: object


def is_subject_pristine(subject: str) -> Precondition:
    return Precondition(subject, 0)


def is_subject_on_playhead(subject: str, playhead: str) -> Precondition:
    return Precondition(subject, int(playhead))


def is_subject_populated(subject: str) -> Precondition:
    return Precondition(subject, -1)


# the version a load returned is the subject's playhead on this store
is_subject_on_version = is_subject_on_playhead


def conninfo() -> str:
    return psycopg.conninfo.make_conninfo(
        host=os.environ.get("DB_HOST", "eventstore"), port=os.environ.get("DB_PORT", "5432"),
        dbname=os.environ.get("DB_NAME", "app"), user=os.environ.get("DB_USER", "app"),
        password=os.environ.get("DB_PASSWORD", "app"), connect_timeout=PG_CONNECT_TIMEOUT_MS // 1000, application_name="app",
    )


class _Pool:
    """At most `size` connections per process, each lent for one statement or one transaction:
    no thread or feed keeps one for its life, so the count never grows with the threads."""

    def __init__(self, size: int) -> None:
        self.slots = threading.BoundedSemaphore(size)
        self.lock = threading.Lock()
        self.idle: list = []

    @contextlib.contextmanager
    def connection(self):
        self.slots.acquire()
        connection = None
        try:
            with self.lock:
                connection = self.idle.pop() if self.idle else None
            if connection is None or connection.closed or connection.broken:
                connection = psycopg.connect(conninfo(), autocommit=True)
            yield connection
            if connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
                with self.lock:
                    self.idle.append(connection)
                connection = None
        finally:
            if connection is not None:
                with contextlib.suppress(Exception):
                    connection.close()
            self.slots.release()


COMMAND_POOL = 10
FEED_POOL = 3
_POOL = _Pool(int(os.environ.get("DB_POOL_SIZE", str(COMMAND_POOL))))
_FEED_POOL = _Pool(FEED_POOL)


def _execute(sql: str, params=(), pool: _Pool = _POOL) -> list:
    with pool.connection() as connection, _within(connection, READ_DEADLINE_MS / 1000, "a read"), connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall() if cursor.description else []


def _execute_feed(sql: str, params=()) -> list:
    return _execute(sql, params, _FEED_POOL)


def hosts() -> list[str]:
    """The host names the store is reached by, for the boot check."""
    return [h for h in os.environ.get("DB_HOST", "eventstore").split(",") if h and not h.startswith("/")]


# every index the event log needs: its name and its definition; one of that name on another table,
# or with other columns, does not count
INDEXES = {
    "eventstore_pkey": "UNIQUE INDEX eventstore_pkey ON public.eventstore USING btree (id)",
    "eventstore_subject_playhead": "UNIQUE INDEX eventstore_subject_playhead ON public.eventstore USING btree (subject, playhead)",
    "eventstore_type_id": "INDEX eventstore_type_id ON public.eventstore USING btree (type, id)",
    "eventstore_payload": "INDEX eventstore_payload ON public.eventstore USING gin (payload jsonb_path_ops)",
}


class SchemaMismatch(RuntimeError):
    """The database holds objects that keep the app's schema from being complete: never transient."""


def prepare() -> None:
    """Create the table, the hash chain and the append function (idempotent, one process at a time),
    then check that each index the event log needs sits on the event table itself."""
    with psycopg.connect(conninfo(), autocommit=False) as connection, _within(connection, WRITE_DEADLINE_MS / 1000, "the schema"):
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
        connection.execute(SCHEMA)
        found = {row[0]: row[1] for row in connection.execute(
            "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE i.indrelid = 'eventstore'::regclass")}
    missing = [name for name, definition in INDEXES.items()
               if not (found.get(name) or "").replace("public.", "").endswith(definition.replace("public.", ""))]
    if missing:
        raise SchemaMismatch(f"the event table lacks its indexes {missing}: objects of these names exist elsewhere")


def _event(row) -> StoreEvent:
    position, subject, playhead, kind, correlation, causation, payload, recorded, source, hash_ = row
    return StoreEvent(id=str(position), position=int(position), type=kind, subject=subject, data=payload,
                      time=recorded, source=source, causation_id=causation, hash=hash_ or None,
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


def _rows(events: list[DomainEvent]) -> Jsonb:
    return Jsonb([{"type": e.type, "payload": e.data} for e in events])


APPEND_BATCH = 32  # appends sharing one commit at most; PostgreSQL keeps 64 subtransactions per transaction


class _Queued:
    """One append waiting for its turn in a shared commit (group commit)."""

    def __init__(self, item: dict) -> None:
        self.item = item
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
        with _POOL.connection() as connection, _within(connection, WRITE_DEADLINE_MS / 1000, "an append"):
            results = connection.execute(
                "SELECT eventstore_append_batch(%s, %s)", (Jsonb([q.item for q in batch]), APPEND_LOCK),
            ).fetchone()[0]
    except Exception as error:
        if len(batch) == 1 or classify(error) != "fatal":
            refused = _refused(error) if isinstance(error, psycopg.Error) else error
            for queued in batch:  # an outage or a timeout answers every append of the batch alike
                queued.answer(refused)
            return
        # the statement as a whole failed (a payload the store refuses): each append answers for itself
        for queued in batch:
            _append_batch([queued])
        return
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
        queued.done.wait()
        return queued.error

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
    """Append a command's events under its subject when every precondition holds: through the
    shared queue (group commit) when no boundary guard must judge, or one transaction under
    the append lock when one must."""
    written(events)
    rows = [{"type": e.type, "payload": e.data} for e in events]
    with otel.write_events("postgresql", [len(json.dumps(row).encode()) for row in rows]):
        _append(subject, events, rows, preconditions, causation, correlation or otel.correlation_id() or str(uuid4()))


def _append(subject: str, events: list[DomainEvent], rows: list[dict], preconditions: list, causation: str | None,
            correlation: str) -> None:
    heads = [p for p in preconditions if isinstance(p, Precondition)]
    guards = [p for p in preconditions if isinstance(p, _Guarded)]
    try:
        if not guards:
            # one round trip that may carry other appends: lock, preconditions, inserts and notify run in the database
            error = _APPENDS.enqueue({
                "subjects": [h.subject for h in heads], "heads": [h.head for h in heads], "subject": subject,
                "events": rows, "source": SOURCE,
                "correlation": correlation, "causation": causation,
            })
            if error is not None:
                raise error
            return
        with (_POOL.connection() as connection, _within(connection, WRITE_DEADLINE_MS / 1000, "an append"),
              connection.transaction()):
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (APPEND_LOCK,))
            for which, precondition in enumerate(preconditions):
                if isinstance(precondition, Precondition):
                    found = connection.execute("SELECT COALESCE(MAX(playhead), 0) FROM eventstore WHERE subject = %s",
                                               (precondition.subject,)).fetchone()[0]
                    if (precondition.head == -1 and found == 0) or (precondition.head != -1 and found != precondition.head):
                        raise PreconditionFailed(which)
                else:
                    precondition.judge(_consulted(connection, precondition.consults))
            # the lock is re-entrant, so the function's own lock call does not wait on this one
            connection.execute("SELECT eventstore_append(%s, %s, %s, %s, %s, %s, %s, %s)",
                               (APPEND_LOCK, [], [], subject, _rows(events), SOURCE, correlation, causation))
    except psycopg.Error as error:
        refused = _refused(error)
        if refused is error:
            raise
        raise refused from None


def _consulted(connection, consults: list) -> list[tuple[str, object]]:
    clauses, params = [], []
    for kind, (narrow, args) in consults:
        clauses.append(f"(type = %s AND {narrow})")
        params += [kind, *args]
    rows = connection.execute(f"SELECT type, payload FROM eventstore WHERE {' OR '.join(clauses)} ORDER BY id",
                              params).fetchall()
    return [(kind, payload) for kind, payload in rows]


def _narrowed(tree: dict, keys: dict) -> tuple[str, list]:
    """The rows a consult's criteria can match, as SQL over the payload: a superset the judge
    re-tests. Only `event.<field> = <key>` on a text value narrows."""
    if tree["t"] == "eq":
        value = keys.get(tree["key"])
        # containment, so the payload's GIN index serves it
        return ("payload @> %s", [Jsonb({tree["field"]: value})]) if isinstance(value, str) else ("TRUE", [])
    if tree["t"] in ("and", "or"):
        (left, lp), (right, rp) = _narrowed(tree["l"], keys), _narrowed(tree["r"], keys)
        return f"({left} {tree['t'].upper()} {right})", lp + rp
    return "TRUE", []


def guard(boundary: dict, keys: dict, judge, selector: str | None = None) -> _Guarded:
    """0007 §5: the instance's events are judged inside the append's transaction under the
    append lock, so no write can come in between the check and the append."""
    consults = [(consult["type"], _narrowed(consult["narrow"], keys)) for consult in boundary["consults"].values()]
    return _Guarded(consults, judge)


def query(selector: tuple[str, list]) -> list[tuple[int, str, object]]:
    """The (id, type, payload) of every event a SQL condition over `eventstore` selects, oldest first."""
    condition, params = selector
    return [(int(i), kind, payload) for i, kind, payload in
            _execute(f"SELECT id, type, payload FROM eventstore WHERE {condition} ORDER BY id", params)]


def head() -> int:
    """The id of the newest event in the store, -1 when it is empty (0007 §5)."""
    return int(_execute("SELECT COALESCE(MAX(id), -1) FROM eventstore")[0][0])


def _after(position: int, types: list | None, limit: int) -> list:
    if types is None:
        return _execute_feed(f"SELECT {_COLUMNS} FROM eventstore WHERE id > %s ORDER BY id LIMIT %s", (position, limit))
    return _execute_feed(f"SELECT {_COLUMNS} FROM eventstore WHERE id > %s AND type = ANY(%s) ORDER BY id LIMIT %s",
                         (position, types, limit))


class _Wake:
    """One LISTEN connection per process: every append's notification wakes every feed at once."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.waiters: list = []
        self.thread = None

    def _listen(self) -> None:
        import time

        while True:
            try:
                with psycopg.connect(conninfo(), autocommit=True) as connection:
                    connection.execute(f"LISTEN {CHANNEL}")
                    self._ring()  # anything appended while no one listened
                    for _ in connection.notifies():
                        self._ring()
            except Exception as error:  # the feeds poll meanwhile; the listener reconnects
                print(f"event store listener reconnects ({type(error).__name__}: {error})", flush=True)
                time.sleep(1)

    def _ring(self) -> None:
        with self.lock:
            waiters, self.waiters = self.waiters, []
        for loop, woken in waiters:
            loop.call_soon_threadsafe(woken.set)

    async def wait(self, timeout: float) -> None:
        with self.lock:
            if self.thread is None:
                self.thread = threading.Thread(target=self._listen, name="eventstore-listen", daemon=True)
                self.thread.start()
            woken = asyncio.Event()
            self.waiters.append((asyncio.get_running_loop(), woken))
        try:
            await asyncio.wait_for(woken.wait(), timeout)
        except TimeoutError:
            pass


_WAKE = _Wake()


async def observe(after: int | None, types: set | None = None):
    """Every event after `after` (None or -1: from the first), then the new ones as they
    come, as FeedItems: `Fed` per event, CONNECTED after each read that found nothing new; ends
    only by an error. With
    `types`, only events of those types are read."""
    position = after if after is not None and after >= 0 else 0
    wanted = sorted(types) if types is not None else None
    while True:
        try:
            rows = await asyncio.wait_for(asyncio.to_thread(_after, position, wanted, FEED_PAGE), READ_DEADLINE_MS / 1000)
        except TimeoutError:
            raise TimeoutError(f"feed read after {position}: no answer within {READ_DEADLINE_MS} ms") from None
        for row in rows:
            event = _event(row)
            position = event.position
            yield Fed(position, event)
        if not rows:
            yield CONNECTED
        if len(rows) < FEED_PAGE:
            await _WAKE.wait(POLL_INTERVAL_MS / 1000)


def recent(count: int) -> list[StoreEvent]:
    """The newest `count` events, newest first: the dev window's slice (0004)."""
    return [_event(row) for row in _execute(f"SELECT {_COLUMNS} FROM eventstore ORDER BY id DESC LIMIT %s", (count,))]


def probe() -> None:
    """A real authenticated call on the event table: raises on a wrong password, database or host."""
    _execute("SELECT count(*) FROM (SELECT 1 FROM eventstore LIMIT 1) any_event")


def verify() -> tuple[int, int | None]:
    """The number of events and the first id whose hash or link is broken (None: intact)."""
    total = _execute("SELECT count(*) FROM eventstore")[0][0]
    return int(total), _execute(VERIFY)[0][0]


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
        return state.startswith("28") or state in _CONFIGURATION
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
        return "transient" if (state.startswith("08") and state != "08P01") or state in _TRANSIENT else "fatal"
    if _tls(error):
        return "fatal"
    # no SQLSTATE: the connection failed or broke (a DNS blip after boot shows degraded after 5 minutes)
    return "transient" if isinstance(error, psycopg.OperationalError) else "fatal"


def _tls(error: psycopg.Error) -> bool:
    """A TLS failure libpq reports as text only (a broken TLS connection is "SSL SYSCALL error")."""
    text = str(error)
    return "SSL error" in text or "certificate" in text or "server does not support SSL" in text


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

VERIFY_COMMAND = '''"""Check the event table's hash chain: exit 1 at the first broken link."""

from __future__ import annotations

import sys

from django.core.management.base import BaseCommand

from shared import store


class Command(BaseCommand):
    help = "Verify the hash chain of the eventstore table."

    def handle(self, *args, **options):
        total, broken = store.verify()
        if broken is not None:
            self.stderr.write(f"hash chain broken at event {broken} of {total}")
            sys.exit(1)
        self.stdout.write(f"hash chain intact over {total} events")
'''

POSTGRES = {
    "name": "django-eventsourcing-postgres",
    "slug": "python",
    "module_store": "postgresql",
    "kind": "PostgreSQL",
    "description": "Django + PostgreSQL event store + MongoDB read models (CQRS, event-sourced, api and worker roles).",
    "store_source": PG_STORE,
    "verify_command": VERIFY_COMMAND,
    "requirements": "psycopg[binary]>=3.2,<4\n",
    "env": {"DB_HOST": "eventstore", "DB_PORT": '"5432"', "DB_NAME": "app", "DB_USER": "app", "DB_PASSWORD": "app"},
    "env_example": "DB_HOST=127.0.0.1\nDB_PORT=5433\nDB_NAME=app\nDB_USER=app\nDB_PASSWORD=app\n",
    "host_ports": "eventstore 5433 and readstore 27018",
    "service": '''  eventstore:
    image: postgres:16-alpine
    # every web thread keeps its connection: room for the web workers' threads
    command: ["postgres", "-c", "max_connections=500"]
    environment:
      POSTGRES_USER: app
      POSTGRES_PASSWORD: app
      POSTGRES_DB: app
    ports:
      - "5433:5432"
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
    "readme": [
        "- **Event store**: **PostgreSQL** (`shared/store.py`): one `eventstore` table, hash-chained",
        "  (`python manage.py eventstore_verify`), appended by `eventstore_append` under advisory",
        "  lock 4711, so ids commit in order; every append notifies the channel `eventstore`.",
        "  A create expects the subject's playhead 0, a mutate the playhead it decided on, a",
        "  boundary write is judged inside the append's transaction under the lock.",
    ],
}

STORES = {"esdb": ESDB, "postgres": POSTGRES}
