"""Feeds and their cursors on the real event stores."""

from __future__ import annotations

import uuid

import psycopg
import pytest
from family_app import ESDB
from live import both, live_app, on_esdb, on_postgres


# blueprint-test: R3-3.fresh-cursor-has-no-position
@both
def test_a_fresh_cursor_has_no_position_and_the_first_event_is_handled(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
ensure()
fresh = [position(), cursor.load("rows_1")]
handled = []
subscribe(handle=lambda event: handled.append(event.id))
wait(300)
fresh.append(position())
append("test.row.a", "/row/1")
until(lambda: handled)
settled("rows_1")
wait(200)
return {"fresh": fresh, "handled": handled, "cursor": position()}
""")
    first = 0 if target == ESDB else 1
    assert got == {"fresh": [None] * 3, "handled": [str(first)], "cursor": first}


NINE = """
boot()
while (store.head() or 0) < 9:
    append("test.row.a", "/row/1")
"""


# blueprint-test: S3-cursor.renamed-subscription-keeps-its-cursor
@both
def test_a_renamed_subscription_goes_on_at_the_cursor_of_its_old_id(target):
    with live_app(target) as app:
        got = app.ask(NINE + """
sid = "policy_block_on_fee_1"
coll("subscriptions").insert_one({"_id": cursor.RENAMED[sid], "position": 7})
started()
seen, handled = [position(sid)], []
follow(sid, types=["test.row.a"], key=lambda event: event.subject, handle=lambda event: handled.append(event.position))
until_cursor(9, sid)
started()
seen.append(position(sid))
return {"seen": seen, "handled": handled}
""")
    assert got == {"seen": [7, 9], "handled": [8, 9]}


# blueprint-test: S3-cursor.renamed-subscription-keeps-its-cursor
@both
def test_without_an_old_cursor_a_renamed_subscription_starts_as_declared(target):
    with live_app(target) as app:
        got = app.ask(NINE + """
started()
return [position("titles_1"), position("policy_block_on_fee_1")]
""")
    assert got == [None, 9]


# blueprint-test: S3-cursor.saved-while-running-and-again-after-a-failure
@both
def test_the_cursor_is_saved_while_the_feed_runs_and_again_after_a_lost_save(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
ensure()
feed3()
saves = []
def see(call):
    if call.op == "update_one" and call.collection == "subscriptions" and "position" in call.args[1].get("$set", {}):
        saves.append(1)
        if len(saves) == lose[0]:
            lost.append(1)
            raise lost_read_store()
lose, lost = [0], []
on_mongo(see)
subscribe()
first = until_cursor(3, "rows_1", 5000)
lose[0] = len(saves) + 1
for n in (4, 5, 6):
    append("test.row.a", f"/row/{n}")
return {"first": first, "second": until_cursor(6, "rows_1", 5000), "lost": len(lost), "state": status()["state"]}
""")
    assert got == {"first": True, "second": True, "lost": 1, "state": "running"}


# blueprint-test: S3-cursor.save-never-moves-back
@both
def test_a_late_save_does_not_move_the_cursor_back(target):
    with live_app(target, events=False) as app:
        got = app.ask("""
ensure()
cursor.save("rows_1", 9)
cursor.save("rows_1", 7)
return position()
""")
    assert got == 9


FILL = """
def fill(kind, count):
    for at in range(0, count, 100):
        store.append("/row/1", [DomainEvent(kind, {}) for _ in range(min(100, count - at))], [])
"""


# blueprint-test: S4.cursor-is-saved-in-bursts
@both
def test_200_events_take_few_cursor_writes(target):
    with live_app(target) as app:
        got = app.ask(FILL + """
boot()
ensure()
fill("test.row.a", 200)
writes, handled = [], []
def see(call):
    if call.op == "update_one" and call.collection == "subscriptions" and any("position" in part for part in call.args[1].values()):
        writes.append(1)
on_mongo(see)
subscribe(key=lambda event: event.id, handle=lambda event: handled.append(event.id))
settled("rows_1")
wait(300)
return {"handled": len(handled), "few": 0 < len(writes) < 50, "last": position() == store.head()}
""")
    assert got == {"handled": 200, "few": True, "last": True}


# blueprint-test: S4.in-flight-and-window-are-bounded
@both
def test_16_events_are_handled_at_once_and_1024_wait_behind_an_open_one(target):
    with live_app(target) as app:
        got = app.ask(FILL + """
boot()
def quiet(count):
    seen = -1
    while seen != count():
        seen = count()
        wait(500)
    return seen
each = lambda event: event.id
ensure()
fill("test.row.a", 40)
go, begun, done = threading.Event(), [], []
def held(event):
    begun.append(1)
    go.wait()
    done.append(1)
subscribe(key=each, handle=held)
at_once = quiet(lambda: len(begun))
go.set()
until(lambda: len(done) == 40)
first = {"atOnce": at_once, "done": len(done)}

fill("test.row.b", 1201)
ensure("wide_1")
release, behind, lock = threading.Event(), [], threading.Lock()
oldest = min(int(e["id"]) for e in events("test.row.b"))
def wide(event):
    if event.position == oldest:
        release.wait()
        return
    behind.append(1)
subscribe("wide_1", ["test.row.b"], each, wide)
until(lambda: len(behind) >= 1000, 30_000)
waiting = quiet(lambda: len(behind))
release.set()
until(lambda: len(behind) == 1200, 30_000)
return {"first": first, "waiting": waiting, "all": len(behind)}
""")
    assert got["first"] == {"atOnce": 16, "done": 40}
    assert (got["waiting"], got["all"]) == (1024, 1200)


# blueprint-test: P1001-2.postgres-feed-waits-for-open-transactions
@on_postgres
def test_a_feed_never_passes_a_position_whose_transaction_is_still_open(target):
    with live_app(target) as app:
        got = app.ask("""
import psycopg
from psycopg.types.json import Jsonb
boot()
ensure()
handled, held = [], []
subscribe(key=lambda event: "one", handle=lambda event: handled.append(event.position))
item = {"subjects": [], "heads": [], "subject": "/row/slow", "events": [{"type": "test.row.a", "payload": {}}], "source": "https://it",
        "correlation": "c", "causation": None}
def slow():
    with psycopg.connect(store.conninfo()) as other:
        for i in range(6):
            with other.transaction():
                other.execute("SELECT eventstore_append_batch_v1(%s, 4711)", (Jsonb([item]),))
                if i == 1:
                    wait(1000)
                    held.append(1)
def fast(w):
    for _ in range(6):
        append("test.row.a", f"/row/{w}")
failed = [repr(e) for e in together(slow, *[lambda w=w: fast(w) for w in range(15)]) if e is not None]
settled("rows_1")
wait(300)
return {"failed": failed, "held": len(held), "handled": len(handled), "different": len(set(handled)),
        "ordered": handled == sorted(handled), "head": position() == store.head()}
""")
    assert got == {"failed": [], "held": 1, "handled": 96, "different": 96, "ordered": True, "head": True}


# blueprint-test: S4.feeds-share-three-connections
@on_postgres
def test_11_subscriptions_share_the_connections_of_one_worker(target):
    with live_app(target) as app:
        got = app.ask("""
import psycopg
boot()
handled = {}
for i in range(11):
    ensure(f"feed_{i}_1")
    subscribe(f"feed_{i}_1", [f"test.row.f{i}"], handle=lambda event, i=i: handled.setdefault(i, time.monotonic()))
admin = psycopg.connect(store.conninfo(), autocommit=True)
held = lambda: admin.execute(
    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()").fetchone()[0]
wait(2500)
idle, most = held(), [0]
start = time.monotonic()
together(*[lambda i=i: append(f"test.row.f{i}", f"/row/{i}") for i in range(11)])
def all_handled():
    most[0] = max(most[0], held())
    return len(handled) == 11
until(all_handled, 10_000)
return {"handled": len(handled), "slowest": max(handled.values()) - start, "idle": idle, "most": most[0]}
""")
    assert got["idle"] <= 3 + 10 + 1 and got["most"] <= 3 + 10 + 1, got
    assert got["handled"] == 11 and got["slowest"] < 2, got


# blueprint-test: S5.append-wakes-an-idle-feed
@on_postgres
def test_an_append_wakes_an_idle_feed(target):
    with live_app(target) as app:
        late = app.ask("""
boot()
ensure()
at = []
subscribe(handle=lambda event: at.append(time.monotonic()))
late = []
for i in range(5):
    wait(2200 + i * 130)  # just after a poll the next one is two seconds away
    at.clear()
    append("test.row.a", f"/row/{i}")
    start = time.monotonic()
    until(lambda: at)
    late.append(at[0] - start)
return late
""")
    assert len(late) == 5 and all(seconds < 1 for seconds in late), late


@pytest.fixture
def bare_role():
    """A login role of its own, made in the test and dropped with everything it was granted."""
    role, opened = "bare_" + uuid.uuid4().hex[:8], []

    def made(env: dict[str, str]) -> dict[str, str]:
        sql = psycopg.connect(host=env["DB_HOST"], port=env["DB_PORT"], dbname=env["DB_NAME"], user=env["DB_USER"],
                              password=env["DB_PASSWORD"], autocommit=True)
        sql.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'pw'")
        opened.append(sql)
        return {"DB_USER": role, "DB_PASSWORD": "pw"}

    made.drop = lambda: [(sql.execute(f"DROP OWNED BY {role}"), sql.execute(f"DROP ROLE {role}"), sql.close()) for sql in opened]
    return made


# blueprint-test: R4-1.insufficient-privilege-is-misconfigured
@on_postgres
def test_a_refused_privilege_is_a_configuration_error(target, bare_role):
    with live_app(target) as app:
        app.ask("boot()")
        try:
            got = app.ask("""
import psycopg
seen = []
for text in ("SELECT * FROM eventstore", "INSERT INTO eventstore DEFAULT VALUES"):
    with psycopg.connect(store.conninfo(), autocommit=True) as bare:
        error = thrown(lambda: bare.execute(text))
        seen.append([error.sqlstate, rule.configuration(error)])
return seen
""", env=bare_role(app.env))
        finally:
            bare_role.drop()
    assert got == [["42501", True]] * 2


# blueprint-test: R4-1.lost-privilege-halts-the-feed-at-three
@on_postgres
def test_a_feed_whose_privilege_is_taken_halts_at_the_third_read_by_name(target, bare_role):
    with live_app(target) as app:
        app.ask("boot()\nfeed3()")
        try:
            role = bare_role(app.env)
            got = app.ask("""
import psycopg
admin = psycopg.connect(store.conninfo(), user=input["DB_USER"], password=input["DB_PASSWORD"], autocommit=True)
role = os.environ["DB_USER"]
admin.execute(f"GRANT SELECT ON eventstore TO {role}")
ensure()
record_pauses()
handled = []
subscribe(handle=lambda event: handled.append(event.id))
until_cursor(3)
before = status()["state"]
admin.execute(f"REVOKE SELECT ON eventstore FROM {role}")
until_state("halted")
halted = status() | {"cursor": position()}
admin.execute(f"GRANT SELECT ON eventstore TO {role}")
admin.execute("SELECT eventstore_append_v1(4711, '{}', '{}', '/row/4', %s, 'https://it', 'c', NULL)",
              (json.dumps([{"type": "test.row.a", "payload": {}}]),))
repaired = app.ops_retry("rows_1")[0]
until_cursor(4)
return {"before": before, "halted": halted, "repaired": repaired, "after": status()["state"], "handled": sorted(handled),
        "cursor": position()}
""", {name: app.env[name] for name in ("DB_USER", "DB_PASSWORD")}, role)
        finally:
            bare_role.drop()
    halted = got.pop("halted")
    assert (halted["state"], halted["attempts"], halted["event"], halted["cursor"]) == ("halted", 3, {"id": "3", "type": "read-after"}, 3)
    assert "permission denied for table eventstore" in halted["error"]
    assert got == {"before": "running", "repaired": 0, "after": "running", "handled": ["1", "2", "3", "4"], "cursor": 4}


# blueprint-test: P1002-10.broken-stream-hands-over-what-came-before
@on_esdb
def test_what_came_before_a_break_of_the_stream_is_handled(target):
    with live_app(target, events=False) as app:
        body = """
stored = [{"type": "event", "data": {"specversion": "1.0", "id": str(n), "source": "https://it", "subject": f"/row/{n}",
           "type": "test.row.a", "time": "2026-01-01T00:00:00.000000000Z", "datacontenttype": "application/json", "data": {},
           "hash": "0", "predecessorhash": "0"}} for n in (1, 2)]
feeds = []
def answer(wire):
    if as_store(wire, [event["data"] for event in stored]):
        return None
    if wire.path != "/api/v2/data/observe-events":
        return wire.send(200, END)
    feeds.append(1)
    if len(feeds) > 1:
        return wire.send(401, "unauthorized") if input == "401" else wire.reset()
    wire.open()
    for event in stored:
        wire.line(event)
    wait(100)
    wire.reset()
os.environ["ESDB_URL"] = stand_in(answer).url
ensure()
record_pauses()
handled = []
subscribe(handle=lambda event: handled.append(event.id))
until_state("halted" if input == "401" else "retrying")
until_cursor(2)
until(lambda: len(feeds) > 1)
return {"handled": handled, "cursor": position(), "state": status()["state"], "attempts": status()["attempts"], "again": len(feeds) > 1}
"""
        reset = app.ask(body, "reset")
        app.ask('coll("subscriptions").drop()')
        refused = app.ask(body, "401")
    assert reset == {"handled": ["1", "2"], "cursor": 2, "state": "retrying", "attempts": 0, "again": True}
    assert refused == {"handled": ["1", "2"], "cursor": 2, "state": "halted", "attempts": 3, "again": True}
