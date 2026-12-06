"""The subscription document on the read store is the family's (blueprint SubscriptionDoc): `position`
null before the first event, counts under `failures.<key>` with a failed read kept apart as
`read:<cursor>`, a read before the first event named `start`; `ops retry` and `ops skip` clear only
the halt they were asked about, and a failed read cannot be skipped (WRONG_EVENT)."""

from __future__ import annotations

import json

import pytest

import support
from support import ADAPTERS

_DRIVER = r'''
import json
from django.core.management import call_command
call_command("boot")
from shared import app, cursor
from shared.mongo import get_db

rows = get_db()["subscriptions"]
sid = cursor.IDS[0]
rows.delete_many({})
cursor.ensure()
fresh = rows.find_one({"_id": sid})
reg = cursor.REGISTRY
reg.read_or_halt(sid, None, ValueError("refused"), 1, [])
reg.failed(sid, ("7", "x.y.z"), ValueError("bad"), 1, [])
counted = rows.find_one({"_id": sid})["failures"]
for attempt in (2, 3):
    reg.read_or_halt(sid, None, ValueError("refused"), attempt, [attempt - 1])
halted = rows.find_one({"_id": sid})
answers = {}
for name, call in (("skip-read", lambda: app.ops_skip(sid, "start")), ("skip-other", lambda: app.ops_skip(sid, "9"))):
    try:
        answers[name] = call()
    except Exception as error:
        answers[name] = [error.error, str(error)]
rows.update_one({"_id": sid}, {"$set": {"event_id": "8"}})  # another halt took its place meanwhile
answers["stale-retry"] = reg.retry.__func__(type("R", (), {"halted": lambda s, x: halted, "statuses": reg.statuses})(), sid)
answers["retry"] = app.ops_retry(sid)
after = rows.find_one({"_id": sid})
print("RESULT" + json.dumps({"fresh": fresh, "counted": counted, "halted": halted, "answers": answers,
                             "after": after}, default=str))
'''


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=support.needs_pg, id="postgres"),
                                     pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="esdb")])
def test_the_subscription_document_is_the_family_shape(tmp_path, adapter):
    # catches `failing` for `failures`, one key for a failed read and an event of the same id, -1
    # for "no event yet", a skip of a failed read, and a repair that clears a halt it never saw
    app = support.write(tmp_path, support.files(adapter, "library"))
    done = support.run_driver(app, _DRIVER, {**support.store_env(adapter), "APP_ROLE": "api"}, timeout=120)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-1500:] + done.stderr[-1500:]
    out = json.loads(line[len("RESULT"):])
    assert "position" in out["fresh"] and out["fresh"]["position"] is None
    assert out["counted"] == {"read:start": 1, "7": 1}
    halted = out["halted"]
    assert (halted["state"], halted["event_id"], halted["event_type"]) == ("halted", "start", "read-after")
    sid = halted["_id"]
    wrong = f"subscription {sid} is halted at read-after start, not at event "
    assert out["answers"]["skip-read"] == ["WRONG_EVENT", wrong + "start"]
    assert out["answers"]["skip-other"] == ["WRONG_EVENT", wrong + "9"]
    assert out["answers"]["stale-retry"] is None
    assert out["answers"]["retry"][0] == 0 and out["after"]["state"] == "running" and "failures" not in out["after"]
