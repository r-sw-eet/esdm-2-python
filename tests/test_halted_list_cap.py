"""HALTED_LIST_CAP (blueprint, 100 per manager): /health lists the first 100 halted instances of a
process manager by instance id, the same ones on every call; `ops status` lists every one and its
exit code sees them all. Real read store."""

from __future__ import annotations

import json

import pytest

import support
from support import ADAPTERS

_DRIVER = """
import json
from shared import app, workers
store = workers.InstanceStore("loan-watch")
store.rows.insert_many([
    {"_id": f"L{i:03d}", "key": f"L{i:03d}", "state": {}, "timers": {}, "position": i, "retired": False,
     "failures": 0, "outbox": [{"id": f"L{i:03d}:charge-fine", "command": "charge-fine", "data": {}}],
     "halted": {"command": {"id": f"L{i:03d}:charge-fine", "type": "charge-fine"}, "error": "boom",
                "attempts": 3, "since": "2026-01-01T00:00:00+00:00"}}
    for i in range(101, 0, -1)])
health = [p["instance"] for p in app.health_body()["haltedProcesses"]]
again = [p["instance"] for p in app.health_body()["haltedProcesses"]]
code, body = app.ops_status()
print("RESULT " + json.dumps({"health": health, "again": again, "code": code,
                              "ops": [p["instance"] for p in body["haltedProcesses"]]}), flush=True)
"""


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=support.needs_pg, id="postgres"),
                                     pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="esdb")])
def test_health_lists_100_halted_instances_by_id_and_ops_status_all(tmp_path, adapter):
    app = support.write(tmp_path, support.files(adapter, "library"))
    done = support.run_driver(app, _DRIVER, support.store_env(adapter), timeout=120)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT ")), "")
    assert line, done.stdout[-1500:] + done.stderr[-3000:]
    found = json.loads(line[len("RESULT "):])
    ids = [f"L{i:03d}" for i in range(1, 102)]
    assert found["health"] == ids[:100] == found["again"]
    assert found["ops"] == ids and found["code"] == 1


# The family's instance document as nimbus writes it (and the bench plants it): no `key` field, the
# instance id is `_id`, `nextDue` in place of `next_due`, `parked` a boolean, a halt without a command.
_NIMBUS_DRIVER = """
import json
from shared import app, workers
store = workers.InstanceStore("loan-watch")
store.rows.insert_many([
    {"_id": f"hl.{i:03d}", "state": {}, "position": 0, "retired": False, "retiredAt": None, "timers": {},
     "nextDue": None, "outbox": [], "parked": False,
     "halted": {"error": "planted", "command": None, "event": None, "attempts": 3, "since": "2026-01-01T00:00:00Z"}}
    for i in range(101, 0, -1)])
health = [p["instance"] for p in app.health_body()["haltedProcesses"]]
code, body = app.ops_status()
print("RESULT " + json.dumps({"health": health, "code": code, "ops": [p["instance"] for p in body["haltedProcesses"]]}),
      flush=True)
"""


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=support.needs_pg, id="postgres"),
                                     pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="esdb")])
def test_a_family_shaped_instance_document_is_listed_by_its_id(tmp_path, adapter):
    app = support.write(tmp_path, support.files(adapter, "library"))
    done = support.run_driver(app, _NIMBUS_DRIVER, support.store_env(adapter), timeout=120)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT ")), "")
    assert line, done.stdout[-1500:] + done.stderr[-3000:]
    found = json.loads(line[len("RESULT "):])
    ids = [f"hl.{i:03d}" for i in range(1, 102)]
    assert found["health"] == ids[:100]
    assert found["ops"] == ids and found["code"] == 1
