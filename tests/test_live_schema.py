"""How the PostgreSQL event store gets its schema, beside running apps and older releases."""

from __future__ import annotations

from live import live_app, on_postgres

INTACT = {"intact": True, "brokenAt": None}

SQL = """
import psycopg
connect = lambda: psycopg.connect(store.conninfo(), autocommit=True)
admin = connect()
add = lambda n: append("library.loan.hold-placed", f"/loan/l{n}", {"id": f"l{n}", "heldFor": "r"})
def reader():
    # a read that keeps its lock on the event table until it is let go
    held = connect()
    held.execute("SET idle_in_transaction_session_timeout = 0")
    held.execute("BEGIN")
    held.execute("SELECT count(*) FROM eventstore")
    return lambda: held.execute("COMMIT")
def timed(task):
    start = time.monotonic()
    task()
    return round((time.monotonic() - start) * 1000)
TRIGGERS = "SELECT tgname::text FROM pg_trigger WHERE tgrelid = 'eventstore'::regclass AND NOT tgisinternal"
"""

# what the start of a release before the versioned names does: its own function and trigger, with another hash
OLDER_BOOT = """
CREATE OR REPLACE FUNCTION eventstore_hash_chain() RETURNS trigger AS $$
BEGIN
    NEW.predecessor_hash := 'older';
    NEW.hash := md5(NEW.id::text);
    RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE OR REPLACE TRIGGER eventstore_hash_chain BEFORE INSERT ON eventstore
    FOR EACH ROW EXECUTE FUNCTION eventstore_hash_chain();
INSERT INTO eventstore (subject, playhead, type, source, correlation_id, payload)
    VALUES ('/loan/older', 1, 'library.loan.hold-placed', 's', 'c', '{}');
"""


# blueprint-test: R8-3.older-release-keeps-the-chain
@on_postgres
def test_an_older_release_that_starts_again_and_writes_leaves_the_chain_intact(target):
    with live_app(target) as app:
        got = app.ask(SQL + """
boot()
add(1)
admin.execute(input)
add(2)
beside = ops("verify").answer
boot()
triggers = [name for name, in admin.execute(TRIGGERS)]
add(3)
return {"beside": beside, "triggers": triggers, "after": ops("verify").answer}
""", OLDER_BOOT)
    assert got == {"beside": {**INTACT, "checked": 3, "unchecked": 0}, "triggers": ["eventstore_hash_chain_v1"],
                   "after": {**INTACT, "checked": 4, "unchecked": 0}}


# blueprint-test: R8-6.complete-schema-is-left-alone
@on_postgres
def test_a_start_on_a_complete_schema_waits_for_no_reader_and_holds_up_no_append(target):
    with live_app(target) as app:
        got = app.ask(SQL + """
boot()
add(1)
release = reader()
start = background(lambda: timed(store.prepare))
wait(300)
appended = timed(lambda: add(2))
until(lambda: start.done, 5000)
release()
return {"appended": appended, "begun": start.value}
""")
    assert got["begun"] is not None and got["begun"] < 2000, got
    assert got["appended"] < 1000, got


# blueprint-test: R8-6.schema-change-gives-way
@on_postgres
def test_a_schema_change_that_waits_for_a_reader_gives_way_to_the_appends(target):
    with live_app(target) as app:
        got = app.ask(SQL + """
boot()
add(1)
admin.execute("ALTER TABLE eventstore ALTER COLUMN correlation_id SET NOT NULL")
release = reader()
first = background(store.prepare)
wait(300)
appended = timed(lambda: add(2))
until(lambda: first.done)
gave = first.error is not None and rule.classify(first.error)
release()
store.prepare()
needed = admin.execute("SELECT attnotnull FROM pg_attribute WHERE attrelid = 'eventstore'::regclass AND attname = 'correlation_id'").fetchone()[0]
return {"appended": appended, "gave": gave, "needed": needed}
""")
    assert (got["gave"], got["needed"]) == ("transient", False), got
    assert got["appended"] < 4000, got


# blueprint-test: R8-6.probe-changes-nothing
@on_postgres
def test_a_probe_runs_no_schema_statement(target):
    with live_app(target) as app:
        got = app.ask(SQL + """
refused = thrown(store.probe)
tables = admin.execute("SELECT count(*) FROM pg_class WHERE relname LIKE 'eventstore%'").fetchone()[0]
boot()
release = reader()
full = background(lambda: timed(store.probe))
until(lambda: full.done, 5000)
release()
return {"empty": rule.configuration(refused), "tables": tables, "full": full.value is not None and full.value < 1000}
""")
    assert got == {"empty": True, "tables": 0, "full": True}


# blueprint-test: R8-6.conflict-is-found-before-any-change
@on_postgres
def test_an_index_conflict_is_found_before_anything_is_changed(target):
    with live_app(target) as app:
        got = app.ask(SQL + """
boot()
add(1)
admin.execute('''ALTER TABLE eventstore DROP COLUMN hash_version; DROP TRIGGER eventstore_hash_chain_v1 ON eventstore;
    DROP INDEX eventstore_payload; CREATE TABLE other (payload jsonb);
    CREATE INDEX eventstore_payload ON other USING gin (payload jsonb_path_ops)''')
shape = lambda: admin.execute("SELECT attname::text FROM pg_attribute WHERE attrelid = 'eventstore'::regclass AND attnum > 0 "
                              "AND NOT attisdropped UNION ALL " + TRIGGERS).fetchall()
before = shape()
refused = thrown(store.prepare)
return {"refused": rule.configuration(refused), "same": shape() == before, "columns": len(before) > 5}
""")
    assert got == {"refused": True, "same": True, "columns": True}


# blueprint-test: R8-6.verify-reads-in-pages
@on_postgres
def test_verify_reads_in_pages_up_to_the_head_at_its_start(target):
    with live_app(target) as app:
        got = app.ask(SQL + """
boot()
page = store.VERIFY_PAGE
rows = 2 * page + 10
def fill(first, last):
    admin.execute("INSERT INTO eventstore (subject, playhead, type, source, payload) SELECT '/row/' || n, 1, 'test.row.a', 's', '{}' "
                  "FROM generate_series(%s::int, %s::int) n ORDER BY n", (first, last))
fill(1, 5000)
fill(5001, rows)
real, reads = store._execute, []
def execute(sql, *more):
    # more rows arrive between the pages: they are not part of this check
    found = real(sql, *more)
    if f"LIMIT {page}" in sql:
        reads.append(1)
        if len(reads) == 1:
            fill(rows + 1, rows + 100)
    return found
store._execute = execute
whole = store.verify()
pages = len(reads)
admin.execute("ALTER TABLE eventstore DISABLE TRIGGER USER")
admin.execute("UPDATE eventstore SET source = 'changed' WHERE id = %s", (page + 1,))
return {"whole": whole, "pages": pages >= 3, "edge": store.verify()["brokenAt"] == str(page + 1)}
""")
    assert got == {"whole": {**INTACT, "checked": 10_010, "unchecked": 0}, "pages": True, "edge": True}


# blueprint-test: R8-11.null-correlation-is-none
@on_postgres
def test_an_event_without_a_correlation_has_none_when_it_is_read(target):
    with live_app(target, env={"DEV_CONSOLE": "true"}) as app:
        got = app.ask(SQL + """
boot()
started()
admin.execute("INSERT INTO eventstore (subject, playhead, type, source, payload) VALUES ('/loan/l1', 1, 'library.loan.hold-placed', 's', %s)",
              (json.dumps({"id": "l1", "heldFor": "r"}),))
answer = get("/_dev/events")
return {"read": [event["correlation"] for event in events()], "status": answer.status, "rows": len(answer.body),
        "text": any(word in answer.text for word in ('"null"', '"None"'))}
""")
    assert got == {"read": [None], "status": 200, "rows": 1, "text": False}


APPENDS = """
import django
django.setup()
from shared import store
from shared.events import DomainEvent
store.append("/loan/other", [DomainEvent("test.loan.n", {})], [])
"""


# blueprint-test: R8-14.idle-transaction-loses-the-append-lock
@on_postgres
def test_an_idle_transaction_loses_the_append_lock(target):
    with live_app(target) as app:
        got = app.ask(SQL + """
boot()
add(1)
def stands_still():
    # a connection the app opened itself, in an open transaction with the append lock
    with store._POOL.within(60_000, "an append") as connection:
        connection.execute("BEGIN")
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (store.APPEND_LOCK,))
        wait(40_000)
held = background(stands_still)
wait(300)
start = time.monotonic()
other = subprocess.run([sys.executable, "-c", input], capture_output=True, text=True)
took = time.monotonic() - start
add(2)
return {"code": other.returncode, "took": took, "within": took * 1000 < store.WRITE_DEADLINE_MS, "events": len(events()), "stderr": other.stderr[-500:]}
""", APPENDS)
    assert (got["code"], got["within"], got["events"]) == (0, True, 3), got
    assert got["took"] >= 4, got
