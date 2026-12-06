"""Family decisions of the round-3 fix pass (blueprint "Round 3 changes"), each run inside the
emitted app against the real stores: one safe id alphabet, the process instance position before
its first event, `halted: false`, Mongo index conflicts, minted ids, the EventSourcingDB probe and
`ops skip-instance` on a timer halt."""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import support
from support import ADAPTERS

BOTH = [pytest.param(ADAPTERS[0], marks=support.needs_pg, id="postgres"),
        pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="esdb")]


def _result(tmp_path, adapter, example: str, source: str, env: dict | None = None) -> dict:
    app = support.write(tmp_path, support.files(adapter, example))
    boot = "from django.core.management import call_command\ncall_command('boot')\n"
    done = support.run_driver(app, boot + source, {**support.store_env(adapter), "APP_ROLE": "api", **(env or {})},
                              timeout=180)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-2000:] + done.stderr[-3000:]
    return json.loads(line[len("RESULT"):])


# ---- R3-1: one safe id alphabet, the one EventSourcingDB accepts in a subject ----------------------

_SAFE_IDS = r'''
import json, uuid
from django.test import Client
from shared import store
client, tag = Client(), uuid.uuid4().hex[:8]
asked = []
append = store.append
store.append = lambda *a, **k: (asked.append(a[0]), append(*a, **k))[1]

def listed(identity):
    answer = client.post("/listing/list-company", data=json.dumps({"id": identity, "name": "Firma",
                         "email": "firma@example.org"}), content_type="application/json")
    body = answer.json()
    return f"{answer.status_code} {(body.get('details') or {}).get('errorCode') or body.get('id') == identity}"

answers = {"dot": listed("a." + tag), "tilde": listed("a~" + tag), "dots": listed(".."), "colon": listed("a:" + tag)}
refused_asked = list(asked)
answers["plain"] = listed("A-b_9" + tag)
print("RESULT" + json.dumps({"answers": answers, "asked": refused_asked}))
'''


@pytest.mark.parametrize("adapter", BOTH)
def test_an_id_outside_the_alphabet_is_400_invalid_id_before_the_store_is_asked(tmp_path, adapter):
    # catches the wider `[A-Za-z0-9._~-]` set: PostgreSQL stored `a.b`, EventSourcingDB was asked
    out = _result(tmp_path, adapter, "external-systems", _SAFE_IDS)
    assert out == {"answers": {"dot": "400 INVALID_ID", "tilde": "400 INVALID_ID", "dots": "400 INVALID_ID",
                               "colon": "400 INVALID_ID", "plain": "200 True"}, "asked": []}


# ---- R3-2: an instance that applied no event has position -1, so event 0 is never passed over -------

_PM_FIRST_EVENT = r'''
import datetime as dt, json
from shared import pm_engine, workers
from shared.mongo import get_db
import dataclasses
base = next(d for d in workers.PROCESS_MANAGERS if d.name == "loan-watch")
failing = [0]

def deadline(state, event, now=None, today=None):
    if failing[0] > 0:
        failing[0] -= 1
        raise TypeError("dueAt is not a date")
    return (event or {}).get("dueAt")

opened_step = dataclasses.replace(base.on_event["loan-opened"],
                                  set={**base.on_event["loan-opened"].set, "deadline": deadline})
definition = dataclasses.replace(base, on_event={**base.on_event, "loan-opened": opened_step})
store = workers.InstanceStore("loan-watch")
rows = get_db()["pm_loan_watch"]

def opened(key):  # EventSourcingDB numbers the first event of an empty store 0
    return {"id": "0", "position": 0, "type": "library.loan.loan-opened", "name": "loan-opened",
            "time": dt.datetime.now(dt.timezone.utc), "data": {"id": key, "dueAt": "2030-01-01T00:00:00.000Z"}}

failing[0] = 1
while not pm_engine.on_event(definition, store, opened("once")):
    pass
once = rows.find_one({"_id": "once"})
failing[0] = 3
while not pm_engine.on_event(definition, store, opened("thrice")):
    pass
halted = rows.find_one({"_id": "thrice"})
repaired = pm_engine.retry_instance(store, "thrice") is not None
pm_engine.drain_inbox(definition, store)
after = rows.find_one({"_id": "thrice"})
print("RESULT" + json.dumps({
    "once": {"position": once["position"], "deadline": once["state"]["deadline"], "count": once.get("stepFailures")},
    "halted": {"position": halted["position"], "attempts": halted["halted"]["attempts"]},
    "repaired": repaired,
    "after": {"position": after["position"], "deadline": after["state"]["deadline"], "halted": after["halted"],
              "parked": after.get("parked")},
}))
'''


@pytest.mark.parametrize("adapter", BOTH)
def test_a_process_instance_that_applied_no_event_has_position_minus_one_and_event_0_applies_on_retry(
        tmp_path, adapter):
    # catches "0 when none": the retry of a first event at store position 0 read it as applied
    out = _result(tmp_path, adapter, "library", _PM_FIRST_EVENT)
    assert out == {"once": {"position": 0, "deadline": "2030-01-01T00:00:00.000Z", "count": None},
                   "halted": {"position": -1, "attempts": 3},
                   "repaired": True,
                   "after": {"position": 0, "deadline": "2030-01-01T00:00:00.000Z", "halted": None, "parked": None}}


# ---- R3-10: `halted: false` is a live instance everywhere it is read -------------------------------

_HALTED_FALSE = r'''
import datetime as dt, json
from shared import app as ops, pm_engine, workers
from shared.mongo import get_db
definition = next(d for d in workers.PROCESS_MANAGERS if d.name == "loan-watch")
store = workers.InstanceStore("loan-watch")
rows = get_db()["pm_loan_watch"]
base = {"state": {"id": "x"}, "position": 5, "retired": False, "retiredAt": None, "timers": {}, "nextDue": None,
        "halted": False}
store.rows  # the indexes first, as the worker has them
rows.insert_one({"_id": "owes", **base, "outbox": [{"id": "loan-watch:owes:5:0", "command": "charge-fine",
                                                    "type": "library.fine.charge-fine", "data": {}}]})
rows.insert_one({"_id": "idle", **base, "outbox": []})
listed = ops.halted_processes()
sent = []
pm_engine.dispatch(definition, store, lambda entry: sent.append(entry["type"]) or "accepted")
pm_engine.on_event(definition, store, {"id": "9", "position": 9, "type": "library.loan.loan-renewed",
                                       "name": "loan-renewed", "time": dt.datetime.now(dt.timezone.utc),
                                       "data": {"id": "idle", "dueAt": "2030-02-01T00:00:00.000Z"}})
idle = rows.find_one({"_id": "idle"})
print("RESULT" + json.dumps({"listed": listed, "sent": sent,
                             "idle": {"position": idle["position"], "parked": idle.get("parked"),
                                      "halted": idle["halted"]}}))
'''


@pytest.mark.parametrize("adapter", BOTH)
def test_a_process_instance_stored_with_halted_false_is_live_not_listed_dispatched_not_parked(tmp_path, adapter):
    # catches a `halted: null` filter that passes over `false` (the command never sent); the step
    # applies and leaves `halted` to the halt and ops lanes, so the `false` it found stays
    out = _result(tmp_path, adapter, "library", _HALTED_FALSE)
    assert out == {"listed": [], "sent": ["library.fine.charge-fine"],
                   "idle": {"position": 9, "parked": None, "halted": False}}


# ---- R3-11: ops skip-instance on a timer halt drops that arming -------------------------------------

_SKIP_TIMER = r'''
import datetime as dt, json
from shared import app as ops, workers
from shared.mongo import get_db
store = workers.InstanceStore("loan-watch")
rows = get_db()["pm_loan_watch"]
store.rows
past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
later = "2031-01-01T00:00:00.000Z"
rows.insert_one({"_id": "l1", "state": {"id": "l1"}, "position": 3, "retired": False, "retiredAt": None, "outbox": [],
                 "timers": {"remind": {"armingId": "a1", "due": past}, "overdue": {"armingId": "a2", "due": later}},
                 "nextDue": past, "halted": {"error": "TypeError: no reminder", "command": None,
                                             "event": {"id": "a1", "type": "timer:remind"}, "attempts": 3,
                                             "since": past},
                 "stepFailures": 3, "failingStep": "timer:remind:a1"})
code, _ = ops.ops_skip_instance(workers.IDS["pm:loan-watch"], "l1", "a1")
doc = rows.find_one({"_id": "l1"})
print("RESULT" + json.dumps({"code": code, "timers": doc["timers"], "nextDue": doc["nextDue"],
                             "halted": doc["halted"], "count": doc.get("stepFailures")}))
'''


@pytest.mark.parametrize("adapter", BOTH)
def test_ops_skip_instance_on_a_timer_halt_drops_that_arming_so_it_never_fires_again(tmp_path, adapter):
    # catches a skip that clears the halt but leaves the firing armed: it fires and halts again
    out = _result(tmp_path, adapter, "library", _SKIP_TIMER)
    assert out == {"code": 0, "timers": {"overdue": {"armingId": "a2", "due": "2031-01-01T00:00:00.000Z"}},
                   "nextDue": "2031-01-01T00:00:00.000Z", "halted": None, "count": None}


# ---- R3-4: MongoDB 7 answers an index conflict with 85 or 86; 68 stays in the classifier -----------

_INDEX_CONFLICT = r'''
import json
from pymongo.errors import OperationFailure
from shared import subscriptions as rule
from shared.mongo import get_db
rows = get_db()["rows"]
rows.create_index([("a", 1)], name="by_a")

def conflict(keys, name):
    try:
        rows.create_index(keys, name=name)
        return "created"
    except Exception as error:
        return {"code": getattr(error, "code", None),
                "kind": "misconfigured" if rule.configuration(error) else str(rule.classify(error))}

exists = OperationFailure("Index with name: by_a already exists", code=68)
print("RESULT" + json.dumps({"sameNameOtherKeys": conflict([("b", 1)], "by_a"),
                             "sameKeysOtherName": conflict([("a", 1)], "a_again"),
                             "code68": "misconfigured" if rule.configuration(exists) else str(rule.classify(exists))}))
'''


@pytest.mark.parametrize("adapter", BOTH[:1])
def test_mongodb_a_live_index_conflict_85_86_is_a_configuration_error_and_so_is_68_through_the_classifier(
        tmp_path, adapter):
    out = _result(tmp_path, adapter, "library", _INDEX_CONFLICT)
    assert out == {"sameNameOtherKeys": {"code": 86, "kind": "misconfigured"},
                   "sameKeysOtherName": {"code": 85, "kind": "misconfigured"}, "code68": "misconfigured"}


# ---- R3-8: minted ids are UUIDv7, a later one sorts later ------------------------------------------

_MINTED = r'''
import json, time
from django.test import Client
client = Client()
body = {"titleId": "t1", "title": "Momo", "authors": "Ende", "subjects": [], "genre": "roman", "branch": "mitte",
        "lat": 0.0, "lng": 0.0, "inventoryNumber": "i1", "shelfMark": "x"}
ids = []
for _ in range(2):
    ids.append(client.post("/circulation/add-copy", data=json.dumps(body), content_type="application/json").json()["id"])
    time.sleep(0.005)
print("RESULT" + json.dumps({"ids": ids}))
'''

_UUID_V7 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


@pytest.mark.parametrize("adapter", BOTH)
def test_a_create_nothing_caused_mints_a_uuidv7_and_a_later_one_sorts_later(tmp_path, adapter):
    # catches UUIDv4 (no order) or another id form
    first, second = _result(tmp_path, adapter, "library", _MINTED)["ids"]
    assert _UUID_V7.match(first) and _UUID_V7.match(second), (first, second)
    assert first < second


def test_the_minted_id_of_a_reaction_stays_uuidv5_of_its_cause():
    files = support.files(ADAPTERS[0], "library")
    namespace: dict = {}
    exec(compile(files["shared/reaction.py"], "reaction.py", "exec"), namespace)
    with namespace["caused_by"]("policy_p_1:7:0"):
        caused = namespace["minted_id"]()
    import uuid

    assert caused == str(uuid.uuid5(uuid.NAMESPACE_URL, "policy_p_1:7:0"))
    import time

    stamps = []
    for _ in range(20):
        stamps.append(namespace["minted_id"]())
        time.sleep(0.002)
    assert all(_UUID_V7.match(x) for x in stamps) and stamps == sorted(stamps)


# ---- R3-9: EventSourcingDB is known by its token answer, never by a header -------------------------

_ESDB_PROBE = r'''
import json, os
from shared import app, store, subscriptions as rule  # app registers the store with the failure rule

def kind():
    try:
        store.probe()
        return "passed"
    except Exception as error:
        return "misconfigured" if rule.configuration(error) else str(rule.classify(error))

def reset():
    store._LOCAL.state = None

answers = {"real": kind()}
for name, url, token in [("wrongToken", os.environ["ESDB_URL"], "not-the-token"),
                         ("stranger", os.environ["STRANGER"], "secret"), ("proxy", os.environ["PROXY"], "secret")]:
    os.environ["ESDB_URL"], os.environ["ESDB_API_TOKEN"] = url, token
    reset()
    answers[name] = kind()
os.environ["ESDB_URL"] = os.environ["PROXY"]
reset()
try:
    store.load("/copy/x")
    answers["proxyCall"] = "answered"
except Exception as error:
    answers["proxyCall"] = str(rule.classify(error))
print("RESULT" + json.dumps(answers))
'''


@pytest.fixture()
def stand_ins():
    def server(status: int, body: bytes):
        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(status)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _answer

            def log_message(self, *args):
                pass

        running = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=running.serve_forever, daemon=True).start()
        return running

    stranger, proxy = server(200, b"ok"), server(503, b"Service Unavailable")
    yield f"http://127.0.0.1:{stranger.server_port}", f"http://127.0.0.1:{proxy.server_port}"
    stranger.shutdown()
    proxy.shutdown()


@support.needs_esdb
def test_the_esdb_probe_knows_the_store_by_its_token_answer(tmp_path, stand_ins):
    # catches a probe that takes any 200 (a stranger passes) and a proxy outage read as misconfigured
    stranger, proxy = stand_ins
    app = support.write(tmp_path, support.files(ADAPTERS[1], "library"))
    done = support.run_driver(app, _ESDB_PROBE, {**support.store_env(ADAPTERS[1]), "STRANGER": stranger,
                                                 "PROXY": proxy}, timeout=120)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-2000:] + done.stderr[-3000:]
    assert json.loads(line[len("RESULT"):]) == {"real": "passed", "wrongToken": "misconfigured",
                                                "stranger": "misconfigured", "proxy": "transient",
                                                "proxyCall": "transient"}


def test_the_esdb_store_has_no_ping():
    # the store's ping is deprecated (Sunset 2027-01-31); the probe is the token answer
    assert "/api/v1/ping" not in support.files(ADAPTERS[1], "library")["shared/store.py"]


# ---- bug class (rust round 2): a boot step waits out every error but a configuration error -------

_BOOT_STEP = r'''
import json
from shared import app
runs = []

def prepare():
    runs.append(1)
    if len(runs) < 3:
        raise RuntimeError("not primary")

app.at_boot(prepare)
print("RESULT" + json.dumps({"runs": len(runs)}))
'''


@pytest.mark.parametrize("adapter", BOTH[:1])
def test_a_boot_step_waits_out_an_error_that_is_not_a_configuration_error(tmp_path, adapter):
    # catches a boot that ends on any error that is not transient (a `not primary`, an index build
    # that fails once): only a configuration error ends it, with 78
    assert _result(tmp_path, adapter, "library", _BOOT_STEP) == {"runs": 3}
