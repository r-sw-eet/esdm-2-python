"""On PostgreSQL a worker with more subscriptions than connections still handles every event, and
holds no more connections than its pool and the one listener: no feed or thread keeps one for life."""

from __future__ import annotations

import time

import pytest

from esdm2python.adapters.django import DjangoEventSourcingAdapter
from support import MONGO, PG, files, needs_pg, run_driver, store_env, write
from support_d import start_worker, stop, until

_POST = """
from shared.runtime import get_app
for i in range(30):
    get_app().run_catalog_title(title=f"T{i}", authors="A", isbn="9780000000001", year=2000, genre="g",
                                subjects=[], branch="b", lat=51.0, lng=-13.0, inventory_number=f"I{i}", shelf_mark="S")
print("posted")
"""


@needs_pg
def test_a_pool_smaller_than_the_subscriptions_still_handles_every_event(tmp_path):
    # catches a feed or lane thread that keeps a connection for its life (11 subscriptions, pool 2)
    psycopg = pytest.importorskip("psycopg")
    pymongo = pytest.importorskip("pymongo")
    adapter = DjangoEventSourcingAdapter()
    app = write(tmp_path, files(adapter, "library"))
    env = {**store_env(adapter), "DB_POOL_SIZE": "2"}
    assert "ok" in run_driver(app, "from shared import app\napp.probe_stores()\nprint('ok')", env).stdout
    host, _, port = PG.partition(":")

    def held() -> int:
        with psycopg.connect(host=host, port=port, dbname="app", user="app", password="app") as admin:
            return admin.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = %s",
                                 (env["DB_NAME"],)).fetchone()[0]

    worker = start_worker(app, env, tmp_path / "worker.log")
    try:
        with pymongo.MongoClient(MONGO) as client:
            db = client[env["MONGO_DB"]]
            # the policies start at the feed's end: post only once every subscription has its cursor
            assert until(lambda: db["subscriptions"].count_documents({"position": {"$exists": True}}) >= 11, timeout=60)
            posted = run_driver(app, _POST, env)
            assert "posted" in posted.stdout, posted.stderr[-2000:]
            assert until(lambda: db["rm_titles"].count_documents({}) == 30, timeout=90), (tmp_path / "worker.log").read_text()[-2000:]
            assert until(lambda: db["rm_catalog"].count_documents({}) >= 30, timeout=90)  # the policy's copies
            # every feed waits with no connection lent: a new event reaches its read model at once
            assert "posted" in run_driver(app, _POST.replace("range(30)", "range(30, 31)"), env).stdout
            assert until(lambda: db["rm_titles"].count_documents({}) == 31, timeout=2, every=0.1)
        time.sleep(1)
        # the command pool (2 here), the family feed pool (3) and the one listener
        assert held() <= 2 + 3 + 1
    finally:
        stop(worker)
