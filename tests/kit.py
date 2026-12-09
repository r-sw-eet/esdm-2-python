"""Copied into a generated app under test as `kit.py`, so its imports are those of the app. It works on real stores."""

from __future__ import annotations

import sys
import time

_really_sleep = time.sleep
_pauses: list[int] | None = None


def _sleep(seconds: float) -> None:
    caller = sys._getframe(1).f_code.co_filename
    if _pauses is not None and seconds >= 0.5 and caller.endswith("shared/subscriptions.py"):
        _pauses.append(round(seconds * 1000))
        seconds = 0.005
    _really_sleep(seconds)


# before the modules of the app bind it as a default
time.sleep = _sleep

from telemetry import measured, spans  # noqa: E402,F401  the modules of the app find its providers when they load

import asyncio  # noqa: E402
import contextlib  # noqa: E402
import copy  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import socket  # noqa: E402
import struct  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from django.test import Client  # noqa: E402
from pymongo import monitoring  # noqa: E402
from pymongo.collection import Collection  # noqa: E402
from pymongo.errors import AutoReconnect  # noqa: E402

from proxy import server_side  # noqa: E402
from shared import app, cursor, feed, inputs, keyed, reaction, readiness, store  # noqa: E402,F401
from shared import subscriptions as rule  # noqa: E402
from shared.events import DomainEvent, StoreEvent, unwrap  # noqa: E402,F401
from shared.mongo import get_db  # noqa: E402

pg = "DB_NAME" in os.environ
store_name = "postgresql" if pg else "eventsourcingdb"

logs: list[dict] = []


class _Kept(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        logs.append({"level": record.levelname.lower(), "category": record.name, "message": record.getMessage(),
                     "error": str(record.exc_info[1]) if record.exc_info else ""})


logging.getLogger().handlers = [_Kept()]
logging.getLogger().setLevel(logging.DEBUG)
logging.getLogger("django").handlers = []
logging.getLogger("django").propagate = True
for _name in ("pymongo", "asyncio", "aiohttp", "psycopg"):
    logging.getLogger(_name).setLevel(logging.ERROR)


def logged(level: str, *texts: str) -> list[dict]:
    return [line for line in logs if line["level"] == level and all(t in f"{line['message']} {line['error']}" for t in texts)]


def wait(ms: float) -> None:
    _really_sleep(ms / 1000)


def until(ask, ms: float = 15_000):
    """Asks until the answer is truthy; the last answer comes back when the time is up."""
    end = time.monotonic() + ms / 1000
    while True:
        answer = ask()
        if answer or time.monotonic() > end:
            return answer
        wait(10)


def together(*calls) -> list:
    """Runs the calls at once; the answer of one that raised is its error."""
    def settled(call):
        try:
            return call()
        except Exception as error:
            return error

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(settled, calls))


def background(call) -> SimpleNamespace:
    """Runs a call on a thread of its own; `done`, `value` and `error` tell how it ended."""
    told = SimpleNamespace(done=False, value=None, error=None)

    def run() -> None:
        try:
            told.value = call()
        except BaseException as error:
            told.error = error
        told.done = True

    told.thread = threading.Thread(target=run, daemon=True)
    told.thread.start()
    return told


def thrown(call):
    try:
        call()
    except BaseException as error:
        return error
    return None


def boot(role: str = "worker") -> None:
    """Connects and makes schema and indexes, like a role of the app without its server or its feeds."""
    app.probe_stores()
    readiness.ensure_indexes()
    if role == "worker":
        readiness.upgrade_rows()
        for manager in readiness.PROCESS_MANAGERS:
            manager.carry_over()


def coll(name: str) -> Collection:
    return get_db()[name]


# ---- HTTP


def _answer(response) -> SimpleNamespace:
    text = response.content.decode()
    try:
        body = json.loads(text)
    except ValueError:
        body = text
    return SimpleNamespace(status=response.status_code, body=body, text=text,
                           headers={name.lower(): value for name, value in response.items()})


def get(path: str, headers: dict | None = None) -> SimpleNamespace:
    return _answer(Client(raise_request_exception=False).get(path, headers=headers or {}))


def post(path: str, body, headers: dict | None = None) -> SimpleNamespace:
    text = body if isinstance(body, (str, bytes)) else json.dumps(body)
    return _answer(Client(raise_request_exception=False).post(path, text, content_type="application/json", headers=headers or {}))


def started() -> None:
    """The command routes take nothing before the worker has stored its start positions."""
    cursor.ensure()


# ---- events


_unchecked = threading.local()
_written = store.written
store.written = lambda events: [inputs.plain(e.data) for e in events] if getattr(_unchecked, "on", False) else _written(events)


def append(kind: str, subject: str, data=None, preconditions=(), causation=None, correlation="c") -> None:
    """Stores an event without the check of its schema, as another release or another app may have."""
    _unchecked.on = True
    try:
        store.append(subject, [DomainEvent(kind, {} if data is None else data)], list(preconditions), causation, correlation)
    finally:
        _unchecked.on = False


def events(kind: str | None = None) -> list[dict]:
    """Every stored event, oldest first."""
    return [{"id": e.id, "type": e.type, "subject": e.subject, "source": e.source, "data": e.data,
             "correlation": e.correlation_id, "causation": e.causation_id}
            for e in reversed(store.recent(5000)) if kind is None or e.type == kind]


def feed3() -> None:
    """Events of type `test.row.a` on the subjects /row/1, /row/2 and /row/3 with the positions 1, 2 and 3."""
    if not pg:  # EventSourcingDB counts from 0
        append("test.row.none", "/none/0")
    for n in (1, 2, 3):
        append("test.row.a", f"/row/{n}")


# ---- subscriptions


def ensure(sid: str = "rows_1", start: str = "beginning") -> None:
    if sid not in cursor.IDS:
        cursor.IDS.append(sid)
    if start == "end" and sid not in cursor.AT_END:
        cursor.AT_END.append(sid)
    others, cursor.IDS = cursor.IDS, [sid]
    try:
        cursor.ensure()
    finally:
        cursor.IDS = others


_watching = threading.Thread(target=feed.watch_standstills, daemon=True)


def subscribe(sid: str = "rows_1", types=("test.row.a",), key=lambda event: event.subject, handle=lambda event: None) -> None:
    subscription = feed.Subscription(sid, frozenset(types), handle, key)

    def run() -> None:
        try:
            asyncio.run(feed.run(subscription))
        except BaseException as error:
            logs.append({"level": "ended", "category": "", "message": repr(error), "error": ""})

    if not _watching.is_alive():
        _watching.start()
    threading.Thread(target=run, daemon=True).start()


def subscription_record(sid: str = "rows_1") -> dict | None:
    return coll("subscriptions").find_one({"_id": sid})


def status(sid: str = "rows_1") -> dict:
    return rule.listing([sid], cursor.REGISTRY.statuses.rows() if sid in cursor.IDS else [])[0]


def position(sid: str = "rows_1") -> int | None:
    return (subscription_record(sid) or {}).get("position")


def until_state(state: str, sid: str = "rows_1", ms: float = 15_000) -> bool:
    return until(lambda: status(sid)["state"] == state, ms)


def until_cursor(at: int, sid: str = "rows_1", ms: float = 15_000) -> bool:
    return until(lambda: position(sid) == at, ms)


def store_event(kind: str, subject: str, data, at: int) -> StoreEvent:
    """An event as the store hands it to a subscription, without a store."""
    return StoreEvent(id=str(at), position=at, type=kind, subject=subject, data=data, time=rule.now(), source="https://it",
                      hash=None, causation_id=None, correlation_id="c")


def subscriptions() -> list:
    from shared.management.commands import worker
    return worker.SUBSCRIPTIONS


def follow(sid: str, **over) -> None:
    """Starts a subscription of the app as its worker does."""
    found = next(s for s in subscriptions() if s.id == sid)
    subscribe(**({"sid": sid, "types": found.types, "key": found.key, "handle": found.handle} | over))


def stored_loan(kind: str, one: str, **data) -> None:
    """The event with every field its schema requires."""
    fields = {"loan-opened": {"copyId": f"c-{one}", "readerId": "r1", "email": "r1@example.org", "title": "T", "status": "on-loan"},
              "loan-renewed": {"status": "on-loan"},
              "loan-returned": {"copyId": f"c-{one}", "returnedOn": "2026-01-01", "status": "returned"}}.get(kind, {})
    append(f"library.loan.{kind}", f"/loan/{one}", {"id": one, **fields, **data})


def loan_opened(one: str) -> None:
    """Its reminder is due since 2020."""
    stored_loan("loan-opened", one, remindAt=DUE["due"], dueAt=LATER["dueAt"])


def settled(sid: str, ms: float = 15_000) -> bool:
    """Waits until the subscription has handled every stored event."""
    return until_cursor(store.head(), sid, ms)


# ---- faults


def record_pauses() -> list[int]:
    """The pauses in ms the failure rule asked for; while it records, each of them is over at once."""
    global _pauses
    _pauses = []
    cursor.REGISTRY.paused = _sleep
    return _pauses


_skew = 0.0


class _Clock:
    """The `time` of one module with other clocks."""

    def __init__(self, *moved: str) -> None:
        self._moved = moved

    def __getattr__(self, name: str):
        real = getattr(time, name)
        return (lambda: real() + _skew) if name in self._moved else real


def advance(ms: float) -> None:
    """Moves the clocks the pauses of the engine and the standstills are measured with; timers and due
    times keep the real one."""
    global _skew
    _skew += ms / 1000


# the engine compares due times with the real clock
process_engine = sys.modules.get("shared.process_engine")
if process_engine is not None:
    process_engine.time = _Clock("monotonic")
rule.time = _Clock("time")


WRITES = ("update_one", "update_many", "insert_one", "delete_one", "delete_many", "bulk_write", "replace_one",
          "find_one_and_update")
READS = ("find_one", "find", "aggregate", "distinct", "count_documents")


class Instead:
    """What a call answers without going to the store."""

    def __init__(self, value) -> None:
        self.value = value


def on_mongo(see):
    """Sees every call of the read store before it runs (`op`, `collection`, `args`, `kwargs`): it may raise
    instead, or act first. The answer ends it."""
    real = {op: getattr(Collection, op) for op in (*WRITES, *READS)}
    inside = threading.local()

    def watched(op):
        def call(self, *args, **kwargs):
            if getattr(inside, "call", False):  # what a test or the driver itself does is not seen
                return real[op](self, *args, **kwargs)
            inside.call = True
            try:
                answer = see(SimpleNamespace(op=op, collection=self.name, args=args, kwargs=kwargs))
                return answer.value if isinstance(answer, Instead) else real[op](self, *args, **kwargs)
            finally:
                inside.call = False
        return call

    for op in real:
        setattr(Collection, op, watched(op))

    def end() -> None:
        for op, call in real.items():
            setattr(Collection, op, call)
    return end


def on_reads(after=lambda read: None) -> list[SimpleNamespace]:
    """Every read the store answered: `op`, `collection`, the `command` and the `docs` it gave. `after` runs behind
    each one. Call it before anything connects."""
    reads: list[SimpleNamespace] = []
    asked: dict[int, dict] = {}
    inside = threading.local()

    class Listener(monitoring.CommandListener):
        def started(self, event) -> None:
            if event.command_name in ("find", "getMore", "aggregate", "distinct", "count") and not getattr(inside, "own", False):
                asked[event.request_id] = event.command

        def failed(self, event) -> None:
            asked.pop(event.request_id, None)

        def succeeded(self, event) -> None:
            command = asked.pop(event.request_id, None)
            if command is None:
                return
            answer = event.reply.get("cursor", {})
            docs = [doc for batch in ("firstBatch", "nextBatch") for doc in answer.get(batch, [])]
            name = command["collection"] if event.command_name == "getMore" else command[event.command_name]
            read = SimpleNamespace(op=event.command_name, collection=name, command=command,
                                   docs=[doc["rows"] if "total" in doc and "rows" in doc else doc for doc in docs])
            reads.append(read)
            inside.own = True
            try:
                after(read)
            finally:
                inside.own = False

    monitoring.register(Listener())
    return reads


def lost_read_store() -> Exception:
    return AutoReconnect("connection closed")


def lost_event_store() -> Exception:
    """An event store that is out of reach, as its own module reports it."""
    if pg:
        import psycopg
        return psycopg.OperationalError("server closed the connection unexpectedly")
    return store.StreamEnded("EventSourcingDB is out of reach")


def service():
    from shared.runtime import get_app
    return get_app()


def on_command(before) -> list[tuple[str, dict, str | None]]:
    """Runs `before(name, data)` ahead of every command the application service gets; it may raise in its
    place, or answer with anything but None instead of the write side. All are recorded, with their cause."""
    sent: list[tuple[str, dict, str | None]] = []
    target = service()
    for attribute in [name for name in dir(target) if name.startswith("run_")]:
        real = getattr(target, attribute)
        name = attribute.removeprefix("run_").replace("_", "-")

        def run(data, _name=name, _real=real, **how):
            sent.append((_name, copy.deepcopy(data), reaction.cause()))
            answer = before(_name, data)
            return _real(data, **how) if answer is None else answer

        setattr(target, attribute, run)
    return sent


def record_commands(answer=lambda name, data: {}) -> list[tuple[str, dict, str | None]]:
    """Takes every command in place of the write side."""
    return on_command(answer)


def on_store(append=None, load=None) -> None:
    """Runs before every append (`subject, events, preconditions`) and every load of a subject."""
    if append is not None:
        real_append = store.append

        def appended(subject, events, preconditions, *more, **named):
            append(subject, events, preconditions)
            return real_append(subject, events, preconditions, *more, **named)

        store.append = appended
    if load is not None:
        real_load = store.load

        def loaded(subject):
            load(subject)
            return real_load(subject)

        store.load = loaded


# ---- the maintenance command, in a process of its own on the same stores


def ops(*args: str) -> SimpleNamespace:
    out = subprocess.run([sys.executable, "manage.py", "ops", *args], capture_output=True, text=True)
    return SimpleNamespace(code=out.returncode, answer=json.loads(out.stdout) if out.stdout.strip() else None, stderr=out.stderr)


# ---- the process manager loan-watch of the library

HALT = {"error": "x", "command": None, "event": {"id": "1", "type": "library.loan.loan-renewed"}, "attempts": 3,
        "since": "2026-01-01T00:00:00.000Z"}
CHARGE = {"id": "loan-watch:l1:1:0", "command": "charge-fine", "type": "library.fine.charge-fine",
          "data": {"id": "f1", "loanId": "l1", "readerId": "r1", "amount": 200}}
DUE = {"armingId": "a1", "due": "2020-01-01T00:00:00.000Z"}
LATER = {"remindAt": "2099-01-01T00:00:00.000Z", "dueAt": "2099-02-01T00:00:00.000Z"}


def base(**over) -> dict:
    return {"_id": "l1", "state": {"id": "l1"}, "position": 1, "retired": False, "retiredAt": None, "timers": {},
            "nextDue": None, "outbox": [], "halted": None, **copy.deepcopy(over)}


def _loan(kind: str, n: int, data: dict) -> dict:
    return {"id": str(n), "position": n, "type": f"library.loan.{kind}", "time": "2026-01-01T00:00:00.000Z",
            "data": {"id": "l1", **data}}


def RENEWED(n: int, **data) -> dict:
    return _loan("loan-renewed", n, {**LATER, **data})


def OVERDUE(n: int) -> dict:
    return _loan("loan-overdue", n, {})


def HELD(n: int) -> dict:
    return _loan("hold-placed", n, {"heldFor": "r2"})


def OPENED(n: int) -> dict:
    return _loan("loan-opened", n, {"copyId": "c1", "readerId": "r1", **LATER})


class LoanWatch:
    """The process manager of the library with its stores, without its feed and without its tick."""

    def __init__(self) -> None:
        self.engine = readiness.PROCESS_MANAGERS[0]
        self.engine.ensure_indexes()
        self.definition = self.engine.definition
        self.rows, self.inbox = self.engine.instances, self.engine.inbox
        self.handle = self.engine.handle
        # the feed stands at the end of an empty store, so a due timer fires at once
        self.feed = SimpleNamespace(newest=lambda: None, reached=lambda: None, running=lambda: True)

    def tick(self) -> None:
        self.engine.tick(self.feed)

    def put(self, doc: dict) -> None:
        self.rows.replace_one({"_id": doc["_id"]}, copy.deepcopy(doc), upsert=True)

    def doc(self, instance: str = "l1") -> dict | None:
        return self.rows.find_one({"_id": instance})

    def dispatch(self, instance: str = "l1") -> None:
        self.engine.dispatch(instance)

    def sends(self, answer=lambda entry: None) -> list[dict]:
        """Takes every command the engine sends, after `answer(entry)`, which may raise."""
        sent: list[dict] = []

        def send(entry: dict) -> None:
            sent.append(copy.deepcopy(entry))
            answer(entry)

        self.engine.send = send
        return sent

    def quiet(self) -> None:
        """Waits for what a tick or a step started on other threads."""
        wait(20)
        until(lambda: not self.engine._sweeping and not self.engine._dispatching)

    def ticks(self, count: int = 1) -> None:
        for _ in range(count):
            self.tick()
            self.quiet()

    def started(self) -> None:
        """The engine as the worker runs it."""
        threading.Thread(target=self.engine.run, args=(self.feed,), daemon=True).start()

    def whole(self, **over) -> None:
        """Feed and engine as the worker runs them."""
        from shared.management.commands import worker
        threading.Thread(target=self.engine.run, args=(worker._FeedOf(self.engine.id),), daemon=True).start()
        follow(self.engine.id, **over)

    def waiting(self) -> list[str]:
        return [entry["_id"] for entry in self.inbox.find().sort("_id", 1)]

    def halted(self) -> list[dict]:
        return self.engine.halted_instances()

    def fails(self, times: int, error=None, on: str = "event") -> list:
        """The first steps raise; the answer has one entry per run."""
        runs: list = []

        def step(real, *args):
            runs.append(1)
            if len(runs) <= times:
                raise error if error is not None else RuntimeError("broken")
            return real(*args)

        self.steps(**{"on_" + on: step})
        return runs

    def steps(self, on_event=None, on_timer=None) -> None:
        """Puts another step in place of those of the definition; each gets the real one first."""
        from shared import process_engine
        if on_event is not None:
            real_event = process_engine.on_event
            process_engine.on_event = lambda *args: on_event(real_event, *args)
        if on_timer is not None:
            real_timer = process_engine.on_timer
            process_engine.on_timer = lambda *args: on_timer(real_timer, *args)


# ---- a server in place of EventSourcingDB


class Wire:
    """One taken connection with what was asked on it."""

    def __init__(self, conn: socket.socket, method: str, path: str, headers: dict, body) -> None:
        self.conn, self.method, self.path, self.headers, self.body = conn, method, path, headers, body

    def send(self, status: int, body, **headers) -> None:
        """A whole answer; a body that is no text is sent as JSON."""
        payload = (body if isinstance(body, str) else json.dumps(body)).encode()
        head = {"content-length": str(len(payload)), "connection": "close", **headers}
        self.conn.sendall((f"HTTP/1.1 {status} X\r\n" + "".join(f"{k}: {v}\r\n" for k, v in head.items()) + "\r\n").encode()
                          + payload)
        self.close()

    def open(self) -> None:
        self.conn.sendall(b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n")

    def line(self, value) -> None:
        part = (json.dumps(value) + "\n").encode()
        self.conn.sendall(f"{len(part):x}\r\n".encode() + part + b"\r\n")

    def reset(self) -> None:
        self.conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        self.conn.close()

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.conn.shutdown(socket.SHUT_RDWR)
        self.conn.close()

    def hold(self) -> None:
        """Leaves the connection open without another byte."""
        threading.Event().wait()


def as_store(wire: Wire, stored: list[dict]) -> bool:
    """Answers a read of the newest event and of the one at a position, as a store with these events does."""
    if wire.path != "/api/v2/data/read-events":
        return False
    options = wire.body["options"]
    found = stored[-1:] if options.get("order") == "antichronological" else [e for e in stored if e["id"] == options["lowerBound"]["id"]]
    wire.send(200, "".join(json.dumps(item) + chr(10) for item in [*({"type": "event", "data": event} for event in found), END]))
    return True


def stand_in(answer, port: int = 0, tls: str | None = None) -> SimpleNamespace:
    """Takes one request per connection and gives each to `answer(wire)`; it records what was asked. `tls` names
    the file with its key and certificate."""
    asked: list[Wire] = []
    secure = server_side(tls)
    listener = socket.create_server(("127.0.0.1", port), backlog=128)

    def serve(conn: socket.socket) -> None:
        text = b""
        try:
            conn = secure(conn)
            while b"\r\n\r\n" not in text:
                part = conn.recv(65536)
                if not part:
                    return conn.close()
                text += part
                if tls is None and text[:1] == b"\x16":  # a TLS client at a server without TLS
                    conn.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    return conn.close()
            head, _, body = text.partition(b"\r\n\r\n")
            first, *lines = head.decode().split("\r\n")
            headers = {line.split(":", 1)[0].lower(): line.split(":", 1)[1].strip() for line in lines}
            while len(body) < int(headers.get("content-length") or 0):
                body += conn.recv(65536)
            method, path, _ = first.split(" ")
            wire = Wire(conn, method, path, headers, json.loads(body) if body else None)
            asked.append(wire)
            answer(wire)
        except OSError:
            pass

    def accept() -> None:
        while True:
            conn, _ = listener.accept()
            threading.Thread(target=serve, args=(conn,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return SimpleNamespace(url=f"http{'s' if tls else ''}://127.0.0.1:{listener.getsockname()[1]}", asked=asked, port=listener.getsockname()[1])


# the answer of EventSourcingDB to a token it accepts
VERIFIED = {"type": "event", "data": {"specversion": "1.0", "type": "io.eventsourcingdb.api.token-verified", "data": {}}}
# the last item of a finite answer; alone it is a read that found nothing
END = {"type": "end", "data": {}}


def refused(code: str) -> str:
    """The body of an answer 200 that refuses a call."""
    error = {"code": "https://docs.eventsourcingdb.io/errors/" + code, "description": "refused by the stand-in"}
    return json.dumps({"type": "error", "data": error}) + chr(10) + json.dumps(END) + chr(10)
