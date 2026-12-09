"""The event store module of a generated app: errors, silence, locks and shared transactions."""

from __future__ import annotations

import pytest
from family_app import FULL
from live import live_app, on_esdb, on_postgres

full = pytest.mark.skipif(not FULL, reason="the full tier is not asked for")

JUDGE = """
def judge(call):
    start = time.monotonic()
    error = thrown(call)
    ms = round((time.monotonic() - start) * 1000)
    if error is None:
        return ["passes", ms, None, None]
    return ["misconfigured" if rule.configuration(error) else rule.classify(error), ms, getattr(error, "kind", None), repr(error)]
def serve(answer):
    server = stand_in(answer)
    os.environ["ESDB_URL"] = server.url
    return server
def first(items, count=1):
    # the first events of a feed
    async def read():
        found = []
        async for item in items():
            if hasattr(item, "event"):
                found.append(item.position)
                if len(found) == count:
                    return found
    return asyncio.run(read())
feed_of = lambda: store.observe(None, {"test.row.a"})
"""

BROKEN = """
from proxy import Proxy
def before_postgres():
    proxy = Proxy(os.environ["DB_HOST"], int(os.environ["DB_PORT"]))
    os.environ.update(DB_HOST="127.0.0.1", DB_PORT=str(proxy.port))
    return proxy
"""


# blueprint-test: R3-9.probe-knows-the-store-by-its-token-answer
@on_esdb
def test_the_probe_knows_the_store_by_its_answer_to_the_token(target):
    with live_app(target, events=False) as app:
        got = app.ask(JUDGE + """
answers = [
    lambda wire: wire.send(200, "ok"),
    lambda wire: wire.send(200, {"type": "something.else"}, server="EventSourcingDB/1.3.0"),
    lambda wire: wire.send(200, VERIFIED),
    lambda wire: wire.send(401, "unauthorized"),
    lambda wire: wire.open(),
    lambda wire: wire.send(200, refused("indexes-rebuilding")),
    lambda wire: wire.send(200, refused("license-invalid")),
]
at = {}
server = serve(lambda wire: at["answer"](wire))
seen = []
for at["answer"] in answers:
    seen.append(judge(store.probe))
return {"seen": [s[0] for s in seen], "late": seen[4][1], "paths": sorted({f"{a.method} {a.path}" for a in server.asked})}
""")
    assert got["seen"] == ["misconfigured", "misconfigured", "passes", "misconfigured", "transient", "transient", "misconfigured"]
    assert 10_000 <= got["late"] <= 12_000
    assert got["paths"] == ["POST /api/v2/system/verify-token"]


# blueprint-test: R3-9.answers-are-classified-by-status-and-body
@on_esdb
def test_an_answer_is_classified_by_its_status_and_its_body(target):
    with live_app(target, events=False) as app:
        got = app.ask(JUDGE + """
answers = [(200, refused("precondition-violated"), {}), (200, refused("event-schema-violated"), {}), (200, refused("capacity-exceeded"), {}),
           (200, '{"type":"event","data":{"id":"0"}}' + chr(10), {}), (401, "unauthorized", {}), (429, "slow down", {}),
           (503, "away", {"server": "EventSourcingDB/1.3.0"}), (503, "away", {}), (400, "bad request", {})]
at = {}
serve(lambda wire: wire.send(*at["answer"][:2], **at["answer"][2]))
seen = []
for at["answer"] in answers:
    kind, _, failure, _ = judge(lambda: append("test.row.a", "/row/1"))
    seen.append([kind, failure])
return seen
""")
    away = ["transient", "unreachable"]
    assert got == [["transient", "conflict"], ["fatal", "refused"], ["misconfigured", "misconfigured"], away,
                   ["misconfigured", "misconfigured"], away, away, away, ["fatal", "refused"]]


# blueprint-test: R14-1.dropped-write-is-sent-once
@on_esdb
def test_a_write_whose_answer_is_lost_is_sent_once(target):
    with live_app(target) as app:
        got = app.ask(JUDGE + """
from proxy import Proxy
host, port = os.environ["ESDB_URL"].removeprefix("http://").split(":")
proxy = Proxy(host, int(port))
os.environ["ESDB_URL"] = f"http://127.0.0.1:{proxy.port}"
sent = []
proxy.seen = lambda side, chunk: sent.append(chunk) if side == "client" else None
seen = []
for how in ("reset", "close"):
    for used in (True, False):  # a failed call drops its connection, so the next one is new
        if used:
            append("test.row.warm", "/warm/1")
        sent.clear()
        taken = proxy.taken
        proxy.arm("HTTP/1.1 200", how, 1, "store")
        kind = judge(lambda: append("test.row.a", f"/row/{how}-{used}"))[0]
        time.sleep(0.2)
        seen.append([kind, b"".join(sent).count(b"POST /api/v2/data/write-events"), proxy.taken - taken])
proxy.disarm()
return {"seen": seen, "hits": proxy.hits, "stored": sorted(e["subject"] for e in events("test.row.a"))}
""")
    assert got == {"seen": [["transient", 1, 0], ["transient", 1, 1]] * 2, "hits": 4,
                   "stored": ["/row/close-False", "/row/close-True", "/row/reset-False", "/row/reset-True"]}


# blueprint-test: R14-1.answer-without-its-end-is-cut-off
@on_esdb
def test_an_answer_without_its_end_item_is_an_outage(target):
    with live_app(target, events=False) as app:
        got = app.ask(JUDGE + """
event = {"specversion": "1.0", "id": "0", "source": "https://it", "subject": "/row/1", "type": "test.row.a", "time": "2026-01-01T00:00:00.000000000Z",
         "datacontenttype": "application/json", "data": {}, "hash": "0", "predecessorhash": "0", "traceparent": None, "tracestate": None}
at = {}
def answer(wire):
    item = {"type": "row", "data": {"value": event}} if wire.path.endswith("query") else {"type": "event", "data": event}
    wire.send(200, "".join(json.dumps(one) + chr(10) for one in [item, *at["end"]]))
serve(answer)
calls = [lambda: append("test.row.a", "/row/1"), lambda: store.load("/row/1"), lambda: store.query("true"), lambda: store.hash_at(0), lambda: store.recent(5)]
seen = []
for at["end"] in ([END], []):
    seen.append([judge(call)[0] for call in calls])
return seen
""")
    assert got == [["passes"] * 5, ["transient"] * 5]


# blueprint-test: R3-9.probe-passes-on-the-real-store
@on_esdb
def test_the_probe_passes_on_the_real_store_with_the_right_token_only(target):
    with live_app(target, events=False) as app:
        body = JUDGE + "return judge(store.probe)[0]"
        assert [app.ask(body), app.ask(body, env={"ESDB_API_TOKEN": "not-the-token"})] == ["passes", "misconfigured"]


# blueprint-test: R3-9.ping-is-never-called
@on_esdb
def test_neither_the_boot_nor_health_calls_the_deprecated_ping(target):
    with live_app(target, "0008-query-parameters", events=False) as app:
        got = app.ask(JUDGE + """
server = serve(lambda wire: wire.send(200, VERIFIED if wire.path == "/api/v2/system/verify-token" else END))
boot()
started()
at_boot = len(server.asked)
answer = get("/health")
return {"status": answer.status, "store": answer.body["status"]["eventStore"], "boot": at_boot > 0,
        "health": len(server.asked) > at_boot,
        "old": [a.path for a in server.asked if a.path.endswith("/ping") or a.path.startswith("/api/v1")]}
""")
    assert got == {"status": 200, "store": "OK", "boot": True, "health": True, "old": []}


# blueprint-test: R3-1.other-store-errors-stay-errors
@on_esdb
def test_a_store_error_on_a_mutate_is_never_an_unknown_id(target):
    with live_app(target, "orders", events=False) as app:
        got = app.ask(JUDGE + """
at = {"answer": None}
def answer(wire):
    if at["answer"] is not None:
        return at["answer"](wire)
    wire.send(200, VERIFIED if wire.path == "/api/v2/system/verify-token" else END)
serve(answer)
boot()
started()
seen = []
for at["answer"] in (lambda wire: wire.send(400, "invalid event type"), lambda wire: wire.send(500, "broken"), lambda wire: wire.reset()):
    told = post("/orders/pay-order", {"id": "x1", "paidAmount": 5})
    seen.append([told.status, told.body["error"], told.body["details"]["errorCode"]])
return seen
""")
    away = [503, "SERVICE_UNAVAILABLE", "STORE_UNAVAILABLE"]
    assert got == [[500, "INTERNAL_SERVER_ERROR", "INTERNAL_SERVER_ERROR"], away, away]


SCHEMAS = """
import urllib.request
boot()
started()
def register(kind):
    schema = {"type": "object", "required": ["payload"], "properties": {"payload": {
        "type": "object", "required": ["grade"], "properties": {"grade": {"type": "string"}}}}}
    told = urllib.request.urlopen(urllib.request.Request(os.environ["ESDB_URL"] + "/api/v2/data/register-event-schema", method="POST",
        headers={"authorization": "Bearer " + os.environ["ESDB_API_TOKEN"], "content-type": "application/json"},
        data=json.dumps({"type": kind, "schema": schema}).encode())).read()
    assert b'"type":"error"' not in told, told
appends = []
on_store(append=lambda subject, events, preconditions: appends.append(events[0].type))
record_pauses()
"""


# blueprint-test: P1002-14.schema-conflict-of-a-reaction-counts
@on_esdb
def test_a_schema_conflict_of_a_reaction_counts_and_halts_at_three(target):
    with live_app(target) as app:
        got = app.ask(SCHEMAS + """
register("library.fine.fine-charged")
register("library.copy.copy-added")
pm = LoanWatch()
pm.put(base(outbox=[CHARGE]))
for _ in range(6):
    pm.tick()
    advance(60_000)
    wait(150)
instance = until(lambda: (pm.doc() or {}).get("halted") and pm.doc())
charged = appends.count("library.fine.fine-charged")
follow("policy_stock_first_copy_1")
append("library.title.title-cataloged", "/title/t1", {"id": "t1", "title": "T", "authors": "A", "isbn": "i", "year": 2020,
       "subjects": ["S"], "genre": "g", "branch": "b", "lat": 1, "lng": 2, "inventoryNumber": "n", "shelfMark": "s"})
until_state("halted", "policy_stock_first_copy_1")
policy = status("policy_stock_first_copy_1")
return {"charged": charged, "pm": [instance["halted"]["attempts"], "schema" in instance["halted"]["error"]],
        "added": appends.count("library.copy.copy-added"), "policy": [policy["state"], policy["attempts"], "schema" in policy["error"]]}
""")
    assert got == {"charged": 3, "pm": [3, True], "added": 3, "policy": ["halted", 3, True]}


# blueprint-test: P1002-14.schema-conflict-is-not-a-lost-race
@on_esdb
def test_a_schema_conflict_of_a_command_is_one_append_and_a_500(target):
    with live_app(target) as app:
        got = app.ask(SCHEMAS + """
register("library.fine.fine-charged")
told = post("/fines/charge-fine", {"id": "f1", "loanId": "l1", "readerId": "r1", "amount": 200})
return {"status": told.status, "error": told.body["error"], "appends": appends}
""")
    assert got == {"status": 500, "error": "INTERNAL_SERVER_ERROR", "appends": ["library.fine.fine-charged"]}


# blueprint-test: S4.silent-eventsourcingdb-ends-the-call
@on_esdb
def test_a_silent_eventsourcingdb_ends_every_call_after_ten_seconds(target):
    with live_app(target, events=False) as app:
        got = app.ask(JUDGE + """
serve(lambda wire: wire.hold())
calls = {"load": lambda: store.load("/row/1"), "append": lambda: append("test.row.a", "/row/1"), "query": lambda: store.query("true"),
         "head": store.head, "recent": lambda: store.recent(50), "probe": store.probe, "feed": lambda: first(feed_of)}
told = together(*[lambda call=call: judge(call) for call in calls.values()])
return [[name, t[0], 9_900 <= t[1] <= 12_000, t[1]] for name, t in zip(calls, told)]
""")
    assert [one[:3] for one in got] == [[name, "transient", True] for name in
                                        ("load", "append", "query", "head", "recent", "probe", "feed")], got


# blueprint-test: S4.silent-eventsourcingdb-ends-the-call
@on_esdb
def test_a_quiet_feed_of_a_real_eventsourcingdb_stays_open_on_its_heartbeats(target):
    with live_app(target) as app:
        got = app.ask(JUDGE + """
boot()
opened = []
real = store._lines
def lines(connection, path, *more, **named):
    opened.append(path)
    return real(connection, path, *more, **named)
store._lines = lines
told = background(lambda: first(feed_of))
wait(25_000)
quiet = told.done
append("test.row.a", "/row/1")
until(lambda: told.done)
return {"opened": opened.count("/api/v2/data/observe-events"), "quiet": quiet, "value": told.value}
""")
    assert got == {"opened": 1, "quiet": False, "value": [0]}


CALLS = """
calls = {"feed": lambda: first(feed_of), "load": lambda: store.load("/row/1"), "head": store.head,
         "boundary": lambda: store.query([{"type": "test.row.a", "data": {}}]), "append": lambda: append("test.row.a", "/row/2"),
         "recent": lambda: store.recent(50), "probe": store.probe, "verify": store.verify}
"""


# blueprint-test: S4.silent-postgres-ends-the-call
@on_postgres
def test_a_postgres_that_falls_silent_ends_the_call_and_the_next_ones_work(target):
    with live_app(target) as app:
        got = app.ask(JUDGE + BROKEN + CALLS + """
proxy = before_postgres()
boot()
append("test.row.a", "/row/1", {"k": "1"})
for call in calls.values():
    call()
# every later call finds an open connection: a new one would end at the shorter bound of the handshake
together(*[lambda: store._execute("SELECT pg_sleep(0.3)")] * 10, *[lambda: store._execute("SELECT pg_sleep(0.3)", (), store._FEED_POOL)] * 3)
proxy.freeze()
silent = together(*[lambda call=call: judge(call) for call in calls.values()])
proxy.thaw()
return {"silent": dict(zip(calls, silent)), "after": {name: judge(call)[0] for name, call in calls.items()}}
""")
    for name, told in got["silent"].items():
        assert told[0] == "transient", (name, told)
        assert 9_900 <= told[1] <= (22_000 if name == "append" else 12_000), (name, told)
    assert got["after"] == dict.fromkeys(("feed", "load", "head", "boundary", "append", "recent", "probe", "verify"), "passes")


# blueprint-test: S4.silent-postgres-ends-the-schema-change
@on_postgres
def test_a_schema_change_that_postgres_does_not_answer_ends_as_an_outage(target):
    with live_app(target) as app:
        got = app.ask(JUDGE + BROKEN + """
proxy = before_postgres()
frozen = []
def seen(side, chunk):
    if side == "client" and b"CREATE TABLE" in chunk:
        frozen.append(1)
        proxy.freeze()
proxy.seen = seen
told = judge(store.prepare)
proxy.seen = None
proxy.thaw()
boot()
append("test.row.a", "/row/1")
return {"frozen": len(frozen), "kind": told[0], "ms": told[1], "stored": len(events())}
""")
    assert (got["frozen"], got["kind"], got["stored"]) == (1, "transient", 1), got
    assert 19_900 <= got["ms"] <= 22_000, got


# blueprint-test: S3-store.lost-answer-is-not-sent-again
@on_postgres
def test_a_batch_whose_answer_is_lost_is_not_sent_again(target):
    with live_app(target) as app:
        got = app.ask(JUDGE + BROKEN + """
proxy = before_postgres()
boot()
append("test.row.a", "/row/0")
# the first append is under way alone, so the next two share a transaction; its answer names two results
proxy.arm("[null, null", "reset", 1, "store")
alone = threading.Event()
def seen(side, chunk):
    if side == "client" and b"/row/1" in chunk:
        alone.set()
        wait(300)
proxy.seen = seen
def late(n):
    alone.wait()
    return judge(lambda: append("test.row.a", f"/row/{n}"))[0]
ends = together(lambda: judge(lambda: append("test.row.a", "/row/1"))[0], lambda: late(2), lambda: late(3))
append("test.row.a", "/row/4")
return {"hits": proxy.hits, "ends": ends, "stored": sorted(e["subject"] for e in events("test.row.a"))}
""")
    assert got == {"hits": 1, "ends": ["passes", "transient", "transient"], "stored": [f"/row/{n}" for n in range(5)]}


# blueprint-test: S3-store.answer-after-a-broken-one-is-whole
@on_postgres
def test_the_answer_after_one_that_broke_off_between_two_rows_is_whole(target):
    with live_app(target, env={"DB_POOL_SIZE": "1"}) as app:
        got = app.ask(JUDGE + BROKEN + CALLS + """
proxy = before_postgres()
store.prepare()
for n in (1, 2, 3):
    append("test.row.a", "/row/1", {"n": n})
calls = {"load": lambda: int(store.load("/row/1").version), "feed": lambda: first(feed_of, 3),
         "boundary": lambda: [kind for kind, _ in store.query([{"type": "test.row.a", "data": {}}])], "recent": lambda: len(store.recent(3)),
         "head": store.head, "append": lambda: append("test.row.a", "/row/2")}
answers = {}
for name, call in calls.items():
    # on one connection of the pool both calls use: the feeds have their own
    proxy.break_after_row = 2
    broken = judge(calls["feed"] if name == "feed" else calls["load"])
    answers[name] = [broken[0], call()]
return {"answers": answers, "hits": proxy.hits}
""")
    kind = "transient"
    assert got == {"answers": {"load": [kind, 3], "feed": [kind, [1, 2, 3]], "boundary": [kind, ["test.row.a"] * 3],
                               "recent": [kind, 3], "head": [kind, 3], "append": [kind, None]}, "hits": 6}


# blueprint-test: S4.append-waits-for-the-lock-up-to-20-seconds
@full
@on_postgres
def test_an_append_waits_for_the_lock_up_to_20_seconds(target):
    with live_app(target) as app:
        got = app.ask(JUDGE + """
import psycopg
boot()
def behind(seconds):
    other = psycopg.connect(store.conninfo(), autocommit=True)
    other.execute("SET statement_timeout = 0")
    other.execute("BEGIN")
    other.execute("SELECT pg_advisory_xact_lock(4711)")
    holding = background(lambda: (other.execute("SELECT pg_sleep(%s)", (seconds,)), other.execute("COMMIT")))
    kind, ms, *_ = judge(lambda: append("test.row.a", f"/row/{seconds}"))
    holding.thread.join()
    return [kind, ms / 1000]
short, long = behind(13), behind(30)
return {"short": short, "long": long, "stored": sum(e["subject"] == "/row/13" for e in events("test.row.a"))}
""")
    assert (got["short"][0], got["stored"], got["long"][0]) == ("passes", 1, "transient"), got
    assert 12 < got["short"][1] < 16, got
    assert 19.9 <= got["long"][1] <= 22, got


# blueprint-test: S3-store.real-store-errors-are-classified
@on_postgres
def test_the_errors_of_a_real_postgres_are_classified(target):
    with live_app(target) as app:
        got = app.ask(JUDGE + """
import psycopg
boot()
connect = lambda **other: psycopg.connect(store.conninfo(), autocommit=True, **other)
sql = connect()
sql.execute("CREATE TABLE probe (n integer NOT NULL)")
def killed():
    pid = sql.info.backend_pid
    ended = background(lambda: sql.execute("SELECT pg_sleep(20)"))
    wait(200)
    connect().execute("SELECT pg_terminate_backend(%s)", (pid,))
    ended.thread.join()
    raise ended.error
calls = [lambda: sql.execute("INSERT INTO probe VALUES ('text')"), lambda: sql.execute("INSERT INTO probe VALUES (NULL)"),
         lambda: connect(password="wrong"), lambda: connect(dbname="nowhere"), lambda: sql.execute("SELECT * FROM not_there"), killed]
return [judge(call)[0] for call in calls]
""")
    assert got == ["fatal", "fatal", "misconfigured", "misconfigured", "misconfigured", "transient"]


SHARED = JUDGE + """
import psycopg
boot()
sql = psycopg.connect(store.conninfo(), autocommit=True)
sql.execute('''CREATE TABLE transactions (id text);
CREATE FUNCTION note() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN INSERT INTO transactions VALUES (pg_current_xact_id()::text); RETURN NULL; END $$;
CREATE TRIGGER note AFTER INSERT ON eventstore FOR EACH STATEMENT EXECUTE FUNCTION note()''')
def one(subject, data, *preconditions):
    error = thrown(lambda: append("test.row.a", subject, data, preconditions=preconditions))
    return "stored" if error is None else "taken" if isinstance(error, store.PreconditionFailed) else type(error).__name__
def call(i):
    if i % 8 == 0 and i < 64:
        return lambda: one("/row/same", {"i": i}, store.is_subject_pristine("/row/same"))
    # PostgreSQL has no NUL in a jsonb text
    return (lambda: one("/row/nul", {"text": "a" + chr(0) + "b"})) if i == 5 else (lambda: one(f"/row/r{i}", {"i": i}))
results = together(*[call(i) for i in range(input)])
same = results[0:64:8]
others = [r for i, r in enumerate(results) if not (i % 8 == 0 and i < 64) and i != 5]
count = lambda what: sql.execute("SELECT count(" + what).fetchone()[0]
return {"commits": count("DISTINCT id) FROM transactions"), "same": [same.count("stored"), same.count("taken")], "nul": results[5],
        "others": set(others) == {"stored"}, "stored": count("*) FROM eventstore"), "chain": store.verify()}
"""


@on_postgres
# blueprint-test: S3-store.appends-share-transactions
@pytest.mark.parametrize(("count", "most"), [(64, 32),
                         # blueprint-test: S3-store.appends-hold-under-load
                         pytest.param(320, 80, marks=full)])
def test_appends_share_transactions_and_fail_alone(target, count, most):
    with live_app(target) as app:
        got = app.ask(SHARED, count)
    stored = count - 7 - 1
    assert got.pop("commits") <= most
    assert got == {"same": [1, 7], "nul": "EventRefused", "others": True, "stored": stored,
                   "chain": {"intact": True, "brokenAt": None, "checked": stored, "unchecked": 0}}


# blueprint-test: S5.postgres-append-is-one-round-trip
@on_postgres
def test_an_append_is_one_round_trip(target):
    with live_app(target) as app:
        got = app.ask(JUDGE + BROKEN + """
import psycopg
listener = psycopg.connect(store.conninfo(), autocommit=True)
proxy = before_postgres()
boot()
# the driver prepares a statement on a connection after a few runs, later ones only run it
for _ in range(12):
    append("test.row.a", "/row/0")
listener.execute("LISTEN eventstore")
turns = []
proxy.seen = lambda side, chunk: turns.append(side) if turns[-1:] != [side] else None
append("test.row.a", "/row/1")
proxy.seen = None
told = [store.head() for _ in listener.notifies(timeout=5, stop_after=1)]
return {"turns": turns, "told": told}
""")
    assert got == {"turns": ["client", "store"], "told": [13]}


# a reader may be blocked again, so each event leads to a write
BLOCKED_AGAIN = [{"file": "model/reader.statemachine.yaml", "from": "{ command: block-reader, from: [active] }",
                  "to": "{ command: block-reader, from: [active, blocked] }"}]


# blueprint-test: S5.each-command-is-one-write-request
@on_esdb
def test_every_command_of_a_policy_is_a_write_request_of_its_own(target):
    with live_app(target, edits=BLOCKED_AGAIN) as app:
        got = app.ask("""
import re
from urllib.parse import urlsplit
from proxy import Proxy
url = urlsplit(os.environ["ESDB_URL"])
proxy = Proxy(url.hostname, url.port)
os.environ["ESDB_URL"] = f"http://127.0.0.1:{proxy.port}"
boot()
started()
for one in ("r1", "r2"):
    append("library.reader.reader-registered", f"/reader/{one}", {"id": one, "name": "R", "email": one + "@example.org"})
    append("library.reader.card-issued", f"/reader/{one}", {"id": one})
for i, reader in enumerate(("r1", "r2", "r1", "r2", "r1")):
    append("library.fine.fine-charged", f"/fine/f{i}", {"id": f"f{i}", "loanId": "l", "readerId": reader, "amount": 1})
charged = [e["id"] for e in events("library.fine.fine-charged")]
lock, parts = threading.Lock(), []
def seen(side, chunk):
    if side == "client":
        with lock:
            parts.append(chunk.decode())
proxy.seen = seen
follow("policy_block_on_fee_1")
settled("policy_block_on_fee_1")
proxy.seen = None
requests = [r for r in re.split("(?:POST|QUERY) ", "".join(parts)) if r.startswith("/api/v2/data/write-events")]
of = lambda one: [charged.index(re.search("policy_block_on_fee_1:([0-9]+):0", r).group(1)) for r in requests if f'"/reader/{one}"' in r]
return {"each": [len(re.findall('"type": ?"library.reader.reader-blocked"', r)) for r in requests], "r1": of("r1"), "r2": of("r2")}
""")
    assert got == {"each": [1] * 5, "r1": [0, 2, 4], "r2": [1, 3]}
