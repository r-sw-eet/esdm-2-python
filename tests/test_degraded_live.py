"""A subscription retrying for more than 5 minutes shows as DEGRADED (1002 §3, §10): /health names
it under `degraded` with its first failure time and error, `ops status` exits 1. On the real
read store, both targets; a retry under 5 minutes stays OK."""

from __future__ import annotations

import json

import pytest

import support
from support import ADAPTERS

_DRIVER = """
import datetime as dt, json
from shared import app, cursor
from shared.mongo import get_db
reg = cursor.REGISTRY
reg.retrying("titles_1", ("41", "read-after"), "TimeoutError: no answer", 0)
reg.retrying("loans_1", ("7", "library.loan.loan-opened"), "ConnectionFailure: refused", 0)
old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=6)).isoformat()
get_db()["subscriptions"].update_one({"_id": "titles_1"}, {"$set": {"since": old}})
body = app.health_body(probe=False)
code, status = app.ops_status()
print("RESULT" + json.dumps({"status": body["status"]["subscriptions"], "degraded": body["degraded"], "ops": code}))
"""


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=support.needs_pg, id="python"),
                                     pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="python-esdb")])
def test_a_subscription_retrying_past_five_minutes_is_degraded_and_ops_status_exits_1(tmp_path, adapter):
    # catches a feed that retries for ever with /health OK, or a degraded list without its since/error
    app = support.write(tmp_path, support.files(adapter, "library"))
    done = support.run_driver(app, _DRIVER, support.store_env(adapter), timeout=120)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-1500:] + done.stderr[-1500:]
    out = json.loads(line[len("RESULT"):])
    assert out["status"] == "DEGRADED" and out["ops"] == 1
    assert [d["id"] for d in out["degraded"]] == ["titles_1"]
    assert out["degraded"][0]["error"] == "TimeoutError: no answer" and out["degraded"][0]["since"]


_OPS = """
import json
from shared.management.commands.ops import answer
out = {"usage": answer(["bogus"])[0], "unknown": answer(["retry", "no_such_1"]),
       "not_halted": answer(["retry", "titles_1"])[0], "status": answer(["status"])[0]}
print("RESULT" + json.dumps(out))
"""


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="python-esdb")])
def test_ops_answers_its_exit_codes_on_the_real_store_and_3_without_one(tmp_path, adapter):
    # catches an ops CLI that answers a bad call, an unknown id or a gone store with the same code
    app = support.write(tmp_path, support.files(adapter, "library"))
    done = support.run_driver(app, _OPS, support.store_env(adapter), timeout=120)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-1500:] + done.stderr[-1500:]
    out = json.loads(line[len("RESULT"):])
    assert out["usage"] == 64 and out["unknown"][0] == 2 and out["unknown"][1]["error"] == "UNKNOWN_SUBSCRIPTION"
    assert out["not_halted"] == 1 and out["status"] == 0
    gone = support.run_driver(app, _OPS.replace('"status": answer(["status"])[0]', '"status": answer(["status"])'),
                              {**support.store_env(adapter), "MONGO_URL": "mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=500"},
                              timeout=120)
    line = next((x for x in gone.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, gone.stdout[-1500:] + gone.stderr[-1500:]
    status = json.loads(line[len("RESULT"):])["status"]
    assert status[0] == 3 and status[1]["error"] == "STORE_UNAVAILABLE"
