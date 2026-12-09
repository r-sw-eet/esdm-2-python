"""The hash chain of the PostgreSQL event store and `ops verify`, on a real PostgreSQL."""

from __future__ import annotations

import subprocess
import sys

import pytest
from family_app import app_env
from live import live_app, on_esdb, on_postgres

INTACT = {"intact": True, "brokenAt": None}

# eight events through the app; `fresh` puts the table back to them before the next change
EIGHT = """
import psycopg
boot()
sql = psycopg.connect(store.conninfo(), autocommit=True)
for n in range(1, 9):
    append("library.loan.hold-placed", f"/loan/l{n}", {"id": f"l{n}", "heldFor": f"r{n}"}, causation=f"cause-{n}")
sql.execute("CREATE TABLE kept AS SELECT * FROM eventstore")
COLUMNS = "id, subject, playhead, type, source, correlation_id, payload, recorded_on, predecessor_hash, hash, causation_id, hash_version"
def fresh():
    sql.execute("ALTER TABLE eventstore DISABLE TRIGGER USER")
    sql.execute("DELETE FROM eventstore")
    sql.execute(f"INSERT INTO eventstore ({COLUMNS}) OVERRIDING SYSTEM VALUE SELECT {COLUMNS} FROM kept")
    sql.execute("ALTER TABLE eventstore ENABLE TRIGGER USER")
def verify():
    told = ops("verify")
    return [told.code, told.answer]
def verified(*statements):
    fresh()
    for statement in statements:
        sql.execute(statement)
    return verify()
"""


# blueprint-test: R7-14.intact-chain-verifies
@on_postgres
def test_an_untouched_store_verifies(target):
    with live_app(target) as app:
        got = app.ask(EIGHT + """
import re
full = verified()
rows = sql.execute("SELECT predecessor_hash, hash, hash_version FROM eventstore ORDER BY id").fetchall()
linked = all(before == ("0" * 64 if i == 0 else rows[i - 1][1]) and re.fullmatch("[0-9a-f]{64}", own) and version == 1
             for i, (before, own, version) in enumerate(rows))
sql.execute("DELETE FROM eventstore")
return {"full": full, "linked": linked, "none": verify()}
""")
    assert got == {"full": [0, {**INTACT, "checked": 8, "unchecked": 0}], "linked": True,
                   "none": [0, {**INTACT, "checked": 0, "unchecked": 0}]}


CHANGES = [
    "subject = '/loan/other'",
    "type = 'library.loan.loan-opened'",
    "source = 'https://other'",
    "correlation_id = NULL",
    "causation_id = NULL",
    """payload = '{"id": "l4", "heldFor": "other"}'""",
    "recorded_on = recorded_on + interval '1 microsecond'",
    "hash = repeat('a', 64)",
    "predecessor_hash = repeat('a', 64)",
]


# blueprint-test: R7-14.changed-field-names-its-event
@on_postgres
def test_a_change_of_any_field_names_its_event(target):
    with live_app(target) as app:
        got = app.ask(EIGHT + """
return [[change, *verified("UPDATE eventstore SET " + change + " WHERE id = 4")] for change in input]
""", CHANGES)
    assert got == [[change, 1, {"intact": False, "brokenAt": "4", "checked": 8, "unchecked": 0}] for change in CHANGES]


# blueprint-test: R7-14.removed-row-names-the-next
@on_postgres
def test_a_removed_row_names_the_next_one(target):
    with live_app(target) as app:
        got = app.ask(EIGHT + """
return [verified("DELETE FROM eventstore WHERE id = 4"), verified("DELETE FROM eventstore WHERE id = 1")]
""")
    assert got == [[1, {"intact": False, "brokenAt": at, "checked": 7, "unchecked": 0}] for at in ("5", "2")]


# blueprint-test: R7-14.swapped-rows-name-the-lower-id
@on_postgres
def test_two_swapped_rows_name_the_lower_id(target):
    with live_app(target) as app:
        # the id takes no update, so the rows trade places by their other columns
        code, answer = app.ask(EIGHT + """
columns = ", ".join(f"{name} = k.{name}" for name in COLUMNS.split(", ")[1:])
return verified("ALTER TABLE eventstore DROP CONSTRAINT eventstore_subject_playhead",
                f"UPDATE eventstore e SET {columns} FROM kept k WHERE k.id = 9 - e.id AND e.id IN (4, 5)")
""")
    # the index is gone, but only a start asks for it
    assert (code, answer["intact"], answer["brokenAt"]) == (1, False, "4")


# blueprint-test: R7-14.reset-version-names-its-row
@on_postgres
def test_a_reset_version_names_its_row(target):
    with live_app(target) as app:
        got = app.ask(EIGHT + """
return [verified(f"UPDATE eventstore SET hash_version = {version} WHERE id = 4") for version in ("NULL", "2")]
""")
    assert got == [[1, {"intact": False, "brokenAt": "4", "checked": 8, "unchecked": 0}]] * 2


# blueprint-test: R7-14.limits-are-as-stated
@on_postgres
def test_a_cut_end_and_a_reset_beginning_do_not_show(target):
    with live_app(target) as app:
        got = app.ask(EIGHT + """
return [verified("DELETE FROM eventstore WHERE id = 8"), verified("UPDATE eventstore SET hash_version = NULL WHERE id <= 3")]
""")
    assert got == [[0, {**INTACT, "checked": 7, "unchecked": 0}], [0, {**INTACT, "checked": 5, "unchecked": 3}]]


# blueprint-test: R7-14.refused-append-leaves-the-chain-intact
@on_postgres
def test_a_refused_append_leaves_the_chain_intact(target):
    with live_app(target) as app:
        got = app.ask(EIGHT + """
count = lambda: sql.execute("SELECT count(*) FROM eventstore").fetchone()[0]
refused = thrown(lambda: append("library.loan.hold-placed", "/loan/l1", {"id": "l1", "heldFor": "r"},
                                preconditions=[store.is_subject_pristine("/loan/l1")])) is not None
after = count()
sql.execute("SELECT nextval(pg_get_serial_sequence('eventstore', 'id'))")  # an id an append used up and gave back
append("library.loan.hold-placed", "/loan/l1", {"id": "l1", "heldFor": "r"}, preconditions=[store.is_subject_populated("/loan/l1")])
last = sql.execute("SELECT max(id) FROM eventstore").fetchone()[0]
return {"refused": refused, "after": after, "gap": last > 9, "verify": verify()}
""")
    assert got == {"refused": True, "after": 8, "gap": True, "verify": [0, {**INTACT, "checked": 9, "unchecked": 0}]}


WRITERS = """
import django
django.setup()
from kit import *
boot()
refused = []
def write(i):
    subject = f"/loan/w{int(sys.argv[1]) + i}"
    for n in range(1, 26):
        wants = [store.is_subject_populated("/loan/none")] if n % 5 == 0 else []
        if thrown(lambda: append("test.loan.n", subject, {"n": n}, preconditions=wants)) is not None:
            refused.append(n)
together(*[lambda i=i: write(i) for i in range(8)])
print(len(refused), end="", flush=True)
os._exit(0)
"""


# blueprint-test: R7-14.parallel-appends-stay-intact
@on_postgres
def test_appends_of_two_processes_keep_one_chain(target):
    with live_app(target) as app:
        app.ask("boot()")
        (app.folder / "writers.py").write_text(WRITERS)
        both = [subprocess.Popen([sys.executable, "writers.py", first], cwd=app.folder, env=app_env(app.env), text=True,
                                 stdout=subprocess.PIPE) for first in ("0", "8")]
        assert [writer.communicate(timeout=120)[0] for writer in both] == ["40", "40"]
        told = app.ops("verify")
    assert (told["code"], told["answer"]) == (0, {**INTACT, "checked": 320, "unchecked": 0})


# the event table of v0.3: a hash of its own, and a correlation that had to be there
OLDER = """
CREATE TABLE eventstore (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, subject TEXT NOT NULL, playhead BIGINT NOT NULL, type TEXT NOT NULL,
    source TEXT NOT NULL, correlation_id TEXT NOT NULL, payload JSONB NOT NULL,
    recorded_on TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT eventstore_subject_playhead UNIQUE (subject, playhead));
INSERT INTO eventstore (subject, playhead, type, source, correlation_id, payload)
    SELECT '/loan/l' || n, 1, 'library.loan.hold-placed', 's', 'c', '{}' FROM generate_series(1, 3) n;
"""
HASHES = """
ALTER TABLE eventstore ADD COLUMN predecessor_hash TEXT NOT NULL DEFAULT '', ADD COLUMN hash TEXT NOT NULL DEFAULT '';
UPDATE eventstore SET hash = md5(id::text), predecessor_hash = md5((id - 1)::text);
"""


# blueprint-test: R7-14.older-store-boots-appends-and-verifies
@on_postgres
@pytest.mark.parametrize("hashed", [False, True])
def test_an_older_store_boots_appends_and_verifies(target, hashed):
    with live_app(target) as app:
        got = app.ask("""
import psycopg
sql = psycopg.connect(store.conninfo(), autocommit=True)
sql.execute(input)
def old():
    rows = [row for row, in sql.execute("SELECT to_jsonb(e) FROM eventstore e WHERE id <= 3 ORDER BY id")]
    return [{"hash": None, "predecessor_hash": None, "causation_id": None, "hash_version": None} | row for row in rows]
before = old()
boot()
for n in (4, 5):
    append("test.loan.n", f"/loan/l{n}")
boot()
told = ops("verify")
rows = sql.execute("SELECT predecessor_hash, hash, hash_version FROM eventstore ORDER BY id").fetchall()
return {"code": told.code, "answer": told.answer, "same": old() == before, "versions": [row[2] for row in rows],
        "third": rows[2][1], "link": rows[3][0]}
""", OLDER + (HASHES if hashed else ""))
    third = "eccbc87e4b5ce2fe28308fd9f2a7baf3"
    assert got == {"code": 0, "answer": {**INTACT, "checked": 2, "unchecked": 3}, "same": True,
                   "versions": [None, None, None, 1, 1], "third": third if hashed else None,
                   "link": third if hashed else "0" * 64}


# blueprint-test: R7-14.verify-without-a-store-exits-3
@on_postgres
def test_verify_without_a_store_exits_3(target):
    with live_app(target, env={"DB_PORT": "1"}) as app:
        told = app.ops("verify")
    assert (told["code"], told["answer"]["error"]) == (3, "STORE_UNAVAILABLE")


# blueprint-test: R7-14.verify-without-a-store-exits-3
@on_postgres
def test_verify_on_a_silent_store_exits_3(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
silent = socket.create_server(("127.0.0.1", 0))
os.environ["DB_PORT"] = str(silent.getsockname()[1])
start = time.monotonic()
told = ops("verify")
return {"code": told.code, "error": told.answer["error"], "bounded": time.monotonic() - start < 15}
""")
    assert got == {"code": 3, "error": "STORE_UNAVAILABLE", "bounded": True}


# blueprint-test: R7-14.verify-is-a-usage-error-on-eventsourcingdb
@on_esdb
def test_verify_is_a_usage_error_on_eventsourcingdb(target):
    with live_app(target, events=False) as app:
        told = app.ops("verify")
    assert (told["code"], told["answer"], "retry-instance" in told["stderr"], "verify" in told["stderr"]) == (64, None, True, False)
