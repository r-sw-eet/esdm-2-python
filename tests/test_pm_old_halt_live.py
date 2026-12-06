"""An older process instance document (no `retired`, `failures` or `parked` yet) halted in an
older shape (`halted: true`, or the bare error text of an earlier release) on the real read
store: /health lists it naming the head outbox command, and `ops skip-instance` can pass that
command over (1001 M11)."""

from __future__ import annotations

import json

import pytest

import support
from support import ADAPTERS

_DRIVER = """
import json
from shared import app, workers
from shared.mongo import get_db
store = workers.InstanceStore("loan-watch")
store.rows.insert_many([
    {"_id": "L1", "key": "L1", "state": {}, "timers": {}, "position": 4,
     "outbox": [{"id": "L1:charge-fine", "command": "charge-fine", "data": {}}], "halted": True},
    {"_id": "L2", "key": "L2", "state": {}, "timers": {}, "position": 5, "retired": False, "failures": 0,
     "outbox": [{"id": "L2:charge-fine", "command": "charge-fine", "data": {}}], "halted": "boom"},
])
listed = app.halted_processes()
code, answer = app.ops_skip_instance("pm_loan_watch_1", "L1", "L1:charge-fine")
print("RESULT" + json.dumps({"listed": listed, "skip": [code, answer], "after": app.halted_processes()}))
"""


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=support.needs_pg, id="postgres"),
                                     pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="esdb")])
def test_an_older_halt_document_is_listed_with_its_command_and_can_be_skipped(tmp_path, adapter):
    # catches a halt listing that reads only the current document shape (an older instance halted
    # for good but missing from /health), a reader that needs every field, or a skip without a command
    app = support.write(tmp_path, support.files(adapter, "library"))
    done = support.run_driver(app, _DRIVER, support.store_env(adapter), timeout=120)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-1500:] + done.stderr[-1500:]
    out = json.loads(line[len("RESULT"):])
    listed = {e["instance"]: e for e in out["listed"]}
    assert set(listed) == {"L1", "L2"}, out["listed"]
    assert listed["L1"]["command"] == {"id": "L1:charge-fine", "type": "charge-fine"}
    assert listed["L1"]["error"] == "unknown" and listed["L1"]["attempts"] == 3
    assert listed["L2"]["error"] == "boom" and listed["L2"]["attempts"] == 3
    assert out["skip"][0] == 0 and out["skip"][1]["command"]["id"] == "L1:charge-fine"
    assert [e["instance"] for e in out["after"]] == ["L2"]


_MOVED = """
import json
from shared import workers
from shared.mongo import get_db
get_db()["pm_instances"].insert_one({"_id": "loan-watch:L9", "manager": "loan-watch",
                                     "record": {"manager": "loan-watch", "key": "L9", "state": {}, "position": 2}})
store = workers.InstanceStore("loan-watch")
record = store.load("L9")
print("RESULT" + json.dumps({"timers": record["timers"], "outbox": record["outbox"], "retired": record["retired"],
                             "left": get_db()["pm_instances"].count_documents({})}))
"""


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=support.needs_pg, id="postgres"),
                                     pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="esdb")])
def test_an_older_instance_record_without_timers_moves_over_at_boot(tmp_path, adapter):
    # catches the boot move of an older record reading `timers` or `outbox` unchecked: the worker
    # would fail every boot on a record an earlier release wrote
    app = support.write(tmp_path, support.files(adapter, "library"))
    done = support.run_driver(app, _MOVED, support.store_env(adapter), timeout=120)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-1500:] + done.stderr[-1500:]
    assert json.loads(line[len("RESULT"):]) == {"timers": {}, "outbox": [], "retired": False, "left": 0}
