"""At boot, a database whose tables were moved aside (their indexes keep the app's names) is a
configuration error: the role exits 78 instead of waiting for ever on a schema it cannot create."""

from __future__ import annotations

import pytest

from esdm2python.adapters.django import DjangoEventSourcingAdapter
from support import ADAPTERS, files, needs_esdb, needs_pg, run_driver, store_env, write

_DRIVER = '''
from shared import app, store
store.prepare()
with store.psycopg.connect(store.conninfo(), autocommit=True) as c:
    c.execute("""DO $ct$ DECLARE r record; BEGIN FOR r IN SELECT schemaname, tablename FROM pg_tables
        WHERE schemaname NOT IN ('pg_catalog','information_schema') LOOP
        EXECUTE format('ALTER TABLE %I.%I RENAME TO %I', r.schemaname, r.tablename, r.tablename || '_moved');
        END LOOP; END $ct$""")
try:
    app.probe_stores()
    print("BOOTED")
except SystemExit as stop:
    print("EXIT", stop.code)
'''


@needs_pg
def test_tables_moved_aside_end_the_boot_with_78(tmp_path):
    # catches a boot that retries a failing CREATE (relation already exists) for ever
    adapter = DjangoEventSourcingAdapter()
    app = write(tmp_path, files(adapter, "library"))
    done = run_driver(app, _DRIVER, store_env(adapter), timeout=60)
    assert "EXIT 78" in done.stdout, done.stdout + done.stderr[-2000:]


_STALE_INDEX = '''
from shared import app, store
with store.psycopg.connect(store.conninfo(), autocommit=True) as c:
    c.execute("CREATE TABLE leftover (type text, id bigint)")
    c.execute("CREATE INDEX eventstore_type_id ON leftover (type, id)")
try:
    app.probe_stores()
    print("BOOTED")
except SystemExit as stop:
    print("EXIT", stop.code)
'''


@needs_pg
def test_a_same_named_index_on_another_table_ends_the_boot_with_78(tmp_path):
    # catches `CREATE INDEX IF NOT EXISTS` passing over the name, so the event log lacks its index
    adapter = DjangoEventSourcingAdapter()
    app = write(tmp_path, files(adapter, "library"))
    done = run_driver(app, _STALE_INDEX, store_env(adapter), timeout=60)
    assert "EXIT 78" in done.stdout, done.stdout + done.stderr[-2000:]


_WRONG_INDEX = '''
from shared import app, store
store.prepare()
with store.psycopg.connect(store.conninfo(), autocommit=True) as c:
    c.execute("DROP INDEX eventstore_type_id")
    c.execute("CREATE INDEX eventstore_type_id ON eventstore (type)")
try:
    app.probe_stores()
    print("BOOTED")
except SystemExit as stop:
    print("EXIT", stop.code)
'''


@needs_pg
def test_an_index_of_the_right_name_with_other_columns_ends_the_boot_with_78(tmp_path):
    # catches a check by name and table only: the feed's (type, id) order has no index to use
    adapter = DjangoEventSourcingAdapter()
    app = write(tmp_path, files(adapter, "library"))
    done = run_driver(app, _WRONG_INDEX, store_env(adapter), timeout=60)
    assert "EXIT 78" in done.stdout, done.stdout + done.stderr[-2000:]


_MONGO_INDEX = '''
from django.core.management import call_command
from shared.mongo import get_db
# a leftover index of the read model's own name over the same key without `unique`
get_db()["rm_catalog"].create_index("id", name="id_1")
try:
    call_command("boot")
    print("BOOTED")
except SystemExit as stop:
    print("EXIT", stop.code)
'''


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=needs_pg, id="postgres"),
                                     pytest.param(ADAPTERS[1], marks=needs_esdb, id="esdb")])
def test_a_read_model_index_conflict_ends_the_boot_with_78(tmp_path, adapter):
    # catches an index conflict (MongoDB 85/86) that ends the boot with a traceback (exit 1, a restart loop)
    app = write(tmp_path, files(adapter, "library"))
    done = run_driver(app, _MONGO_INDEX, {**store_env(adapter), "APP_ROLE": "api"}, timeout=90)
    assert "EXIT 78" in done.stdout, done.stdout + done.stderr[-2000:]
