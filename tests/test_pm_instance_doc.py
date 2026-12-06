"""The process instance document on the real read store is the family's (blueprint section 7), field
by field: `_id`, `state`, `position`, `retired`, `retiredAt`, `timers` (name -> {armingId, due}),
`nextDue` (ISO text), `outbox` ({id, command, type, data}), `halted`, and `failures`,
`stepFailures`, `failingStep`, `parked` only while they mean something; no `key`, `manager`,
`pending`, `strikes`. A document this engine wrote before is rewritten once at start."""

from __future__ import annotations

import json
import re

import pytest

import support
from support import ADAPTERS

_DRIVER = """
import datetime as dt
import json
from shared import pm_engine, workers
from shared.mongo import get_db

rows = get_db()["pm_loan_watch"]
rows.insert_one({"_id": "L0", "manager": "loan-watch", "key": "L0", "state": {"id": "L0"}, "position": -1,
                 "retired": False, "retiredAt": None, "halted": None, "failures": 2, "pending": True, "parked": 2,
                 "timers": {"remind": {"armingId": "L0:remind:e3", "due": "2026-01-01T00:00:00+00:00"}},
                 "next_due": dt.datetime(2026, 1, 1),
                 "outbox": [{"id": "loan-watch:L0:e3:0", "command": "remind-borrower", "data": {"id": "L0"},
                             "strikes": 2}]})
definition = next(d for d in workers.PROCESS_MANAGERS if d.name == "loan-watch")
store = workers.InstanceStore("loan-watch")
past = "2026-01-01T00:00:00Z"
pm_engine.on_event(definition, store, {"id": "7", "position": 7, "type": "library.loan.loan-opened",
                                       "name": "loan-opened", "time": dt.datetime.now(dt.timezone.utc),
                                       "data": {"id": "L1", "copyId": "c", "readerId": "r", "email": "e",
                                                "title": "t", "dueAt": past, "remindAt": past, "status": "on-loan"}})
opened = rows.find_one({"_id": "L1"})
pm_engine.fire_due(definition, store, dt.datetime.now(dt.timezone.utc))
fired = rows.find_one({"_id": "L1"})
print("RESULT" + json.dumps({"opened": opened, "fired": fired, "old": rows.find_one({"_id": "L0"})}, default=str))
"""

_ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_FIELDS = {"_id", "state", "position", "retired", "retiredAt", "timers", "nextDue", "outbox", "halted"}


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=support.needs_pg, id="postgres"),
                                     pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="esdb")])
def test_the_instance_document_is_the_family_shape_and_an_older_one_is_rewritten(tmp_path, adapter):
    # catches a document with this generator's own fields (key, manager, pending, next_due as a
    # date, parked as a count, strikes on the entry), which the bench plants and nimbus reads
    app = support.write(tmp_path, support.files(adapter, "library"))
    done = support.run_driver(app, _DRIVER, support.store_env(adapter), timeout=120)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-1500:] + done.stderr[-1500:]
    out = json.loads(line[len("RESULT"):])
    opened, fired, old = out["opened"], out["fired"], out["old"]

    assert set(opened) == _FIELDS, opened
    assert opened["position"] == 7 and opened["retired"] is False and opened["outbox"] == []
    remind = opened["timers"]["remind"]
    assert set(remind) == {"armingId", "due"} and _UUID.match(remind["armingId"]) and _ISO.match(remind["due"])
    assert opened["nextDue"] == remind["due"]

    assert set(fired) == _FIELDS and fired["nextDue"] is None and fired["timers"] == {}
    [command] = fired["outbox"]
    assert command == {"id": f"loan-watch:L1:{remind['armingId']}:0", "command": "remind-borrower",
                       "type": "library.loan.remind-borrower", "data": command["data"]}

    assert set(old) == _FIELDS | {"failures", "parked"}, old
    assert old["failures"] == 2 and old["parked"] is True and old["position"] == -1
    assert old["nextDue"] == "2026-01-01T00:00:00.000Z"
    assert old["outbox"] == [{"id": "loan-watch:L0:e3:0", "command": "remind-borrower", "type": "remind-borrower",
                              "data": {"id": "L0"}}]
