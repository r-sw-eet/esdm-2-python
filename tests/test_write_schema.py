"""The write side stores nothing its own readers refuse (1002 §15): every append checks each
payload against the event schema the feeds decode with, items of arrays and properties of
objects included; a mismatch answers 400 INVALID_INPUT with details.errorCode SCHEMA_MISMATCH
and stores nothing, and a reaction command counts it as a refusal of the command itself.
Live on both stores with the generated search app."""

from __future__ import annotations

import json
import sys
import types

import pytest

import support
from esdm2python.runtime import subscriptions as rule
from support import ADAPTERS, files

_DRIVER = """
import json
from django.test import Client
from shared import store
from shared.errors import to_http
from shared.runtime import get_app
store.prepare()
app = get_app()
out = {}
answer = Client().post("/listing/list-company", data=json.dumps({"slug": "acme", "name": "Acme", "city": "X",
    "district": "Y", "branchCodes": ["CT-1", 7], "branchTitles": [], "description": "", "lat": 1.0, "lng": 2.0,
    "listedOn": "2026-01-01"}), content_type="application/json")
out["http"] = [answer.status_code, json.loads(answer.content)]
before = len(store.recent(1000))
try:
    app.run_list_company("acme", "Acme", "X", "Y", ["CT-1", 7], [], "", 1.0, 2.0, "2026-01-01")
    out["service"] = "stored"
except Exception as error:
    out["service"] = to_http(error, "list-company")
    out["code"] = type(error).__name__
out["stored"] = len(store.recent(1000)) - before
print("RESULT" + json.dumps(out))
"""


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=support.needs_pg, id="python"),
                                     pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="python-esdb")])
def test_a_write_whose_payload_breaks_the_event_schema_is_refused_and_stores_nothing(tmp_path, adapter):
    # catches a write side that checks only the HTTP input: a reaction, webhook or service call
    # with `branchCodes: ["CT-1", 7]` stored an event the projection then halts on
    app = support.write(tmp_path, files(adapter, "search"))
    done = support.run_driver(app, _DRIVER, support.store_env(adapter), timeout=120)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-1500:] + done.stderr[-1500:]
    out = json.loads(line[len("RESULT"):])
    assert out["http"][0] == 400
    assert out["service"] is not None and out["service"] != "stored", out
    status, body = out["service"]
    assert status == 400 and body["error"] == "INVALID_INPUT" and body["details"]["errorCode"] == "SCHEMA_MISMATCH"
    assert out["stored"] == 0


@pytest.fixture(params=ADAPTERS, ids=["python", "python-esdb"])
def events(request, monkeypatch):
    module = types.ModuleType("shared.events")
    monkeypatch.setitem(sys.modules, "shared.events", module)
    exec(compile(files(request.param, "search")["shared/events.py"], "shared/events.py", "exec"), module.__dict__)
    return module


class _Event:
    def __init__(self, data) -> None:
        self.id, self.type, self.data = "9", "directory.company.listed", data


@pytest.mark.parametrize("codes", [["CT-1", 7], [None], [["CT-1"]]])
def test_a_stored_event_with_a_wrong_array_item_is_undecodable(events, codes):
    # catches a decoder that checks only the top-level type of an array field
    with pytest.raises(events.UndecodableEvent):
        events.decoded(_Event({"id": "c1", "branchCodes": codes}))
    assert events.decoded(_Event({"id": "c1", "branchCodes": ["CT-1"]}))["branchCodes"] == ["CT-1"]


def test_object_properties_are_checked_at_every_depth_and_undeclared_keys_kept(events):
    # catches a check that stops at the top level of an object field, or drops unknown keys
    shape = {"type": "object", "properties": {"street": "string",
                                              "geo": {"type": "object", "properties": {"lat": "number"}}}}
    assert events.mismatch_of(shape, {"street": "A", "geo": {"lat": 1.5}, "extra": 1}, "address") is None
    assert "address.geo.lat" in events.mismatch_of(shape, {"street": "A", "geo": {"lat": "x"}}, "address")
    assert "address.street" in events.mismatch_of(shape, {"street": 3}, "address")


def test_a_reaction_command_refused_for_its_schema_counts_as_an_attempt():
    # catches a schema refusal taken as the domain's final no (sent once, dropped)
    errors = types.ModuleType("shared.errors")
    exec(compile(files(ADAPTERS[0], "search")["shared/errors.py"], "shared/errors.py", "exec"), errors.__dict__)
    assert rule.classify(errors.EventSchemaMismatch("directory.company.listed", "branchCodes[1] is not of type string")) \
        == rule.FATAL


def test_a_command_input_is_checked_at_every_depth():
    # catches an input check that stops at the top level: an array of objects or an object
    # property of the wrong type reached the decider unchecked
    module = types.ModuleType("shared.inputs")
    exec(compile(files(ADAPTERS[0], "search")["shared/inputs.py"], "shared/inputs.py", "exec"), module.__dict__)
    rows = {"type": "object", "properties": {"sku": "string", "qty": "integer"}}
    assert module.array({"lines": [{"sku": "a", "qty": 1, "note": "kept"}]}, "lines", None, rows) == \
        [{"sku": "a", "qty": 1, "note": "kept"}]
    for bad in ([{"sku": "a", "qty": "1"}], [None], ["a"]):
        with pytest.raises(module.BadInput):
            module.array({"lines": bad}, "lines", None, rows)
    with pytest.raises(module.BadInput):
        module.obj({"address": {"geo": {"lat": "x"}}}, "address", None,
                   {"geo": {"type": "object", "properties": {"lat": "number"}}})
    assert module.obj({"address": {"geo": {"lat": 1.5}}}, "address", None,
                      {"geo": {"type": "object", "properties": {"lat": "number"}}}) == {"geo": {"lat": 1.5}}
