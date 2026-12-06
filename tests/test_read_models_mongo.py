"""The PostgreSQL target keeps its read models in MongoDB, as the EventSourcingDB target does: the
worker folds the events of the `eventstore` table into `rm_<read model>` rows that carry the
position of their last event, and an event folded again (a cursor moved back) changes nothing.
Needs ESDM2PYTHON_TEST_PG and ESDM2PYTHON_TEST_MONGO."""

from __future__ import annotations

import json

import pytest

from esdm2python.adapters.django import DjangoEventSourcingAdapter
from support import MONGO, files, needs_pg, run_driver, store_env, write
from support_d import start_worker, stop, until

pytestmark = needs_pg

WRITES = r'''
from django.core.management import call_command
call_command("boot")
from shared.runtime import get_app
app = get_app()
ids = [app.run_list_company(f"s{i}", f"Müller {i}", "Olda", ["25"], "2021-01-1" + str(i)) for i in range(3)]
app.run_rename_company(ids[1], "Öl AG")
print(json.dumps(ids))
'''


def test_the_postgres_worker_folds_into_mongo_rows_and_a_replay_changes_nothing(tmp_path):
    # catches read models kept in PostgreSQL tables, and a fold that writes an older event over a
    # newer row (a replay put the first name back after the rename)
    pymongo = pytest.importorskip("pymongo")
    app = write(tmp_path, files(DjangoEventSourcingAdapter, "directory"))
    env = store_env(DjangoEventSourcingAdapter)
    done = run_driver(app, "import json\n" + WRITES, {**env, "APP_ROLE": "api"})
    assert done.returncode == 0, done.stderr[-3000:]
    ids = json.loads(done.stdout.strip().splitlines()[-1])
    db = pymongo.MongoClient(MONGO)[env["MONGO_DB"]]
    rows = db["rm_companies"]

    def settled():
        found = {r["id"]: r for r in rows.find({}, {"_id": 0})}
        return found if len(found) == 3 and found[ids[1]]["name"] == "Öl AG" else None

    log = tmp_path / "worker.log"
    worker = start_worker(app, env, log)
    try:
        first = until(settled)
    finally:
        stop(worker)
    assert first, log.read_text()[-3000:]
    positions = {key: row["_position"] for key, row in first.items()}
    assert all(isinstance(p, int) for p in positions.values())
    assert positions[ids[1]] > positions[ids[2]]  # the rename came after every listing
    head = max(positions.values())

    db["subscriptions"].update_one({"_id": "companies_1"}, {"$set": {"position": -1}})
    worker = start_worker(app, env, log)
    try:
        replayed = until(lambda: (db["subscriptions"].find_one({"_id": "companies_1"}) or {}).get("position") == head)
    finally:
        stop(worker)
    assert replayed, log.read_text()[-3000:]
    assert {r["id"]: r for r in rows.find({}, {"_id": 0})} == first
