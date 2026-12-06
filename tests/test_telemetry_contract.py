"""The family telemetry contract (blueprint R3-5 to R3-8) inside the emitted app, read with
in-memory exporters: exactly the server, `router.route` and `<store>.writeEvents` spans with their
attributes, the router and store metrics with their units and labels; a JSON command body that a
field read refuses is a failed route, only a body that is not JSON is refused before the router;
query refusals carry INVALID_PARAMETER / UNKNOWN_PARAMETER and fail their route."""

from __future__ import annotations

import json

import pytest

import support
from support import ADAPTERS

_DRIVER = r'''
import json, uuid
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
spans = InMemorySpanExporter()
provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(spans))
trace.set_tracer_provider(provider)
reader = InMemoryMetricReader()
metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
from django.core.management import call_command
call_command("boot")
from django.test import Client
client, tag = Client(), uuid.uuid4().hex[:8]

def company(slug, name="Firma"):
    return json.dumps({"slug": slug, "name": name, "district": "ML", "branchCodes": [], "listedOn": "2026-01-01"})

def call(method, path, body=None):
    if method == "POST":
        answer = client.post(path, data=body, content_type="application/json")
    else:
        answer = client.get(path)
    out = answer.json()
    return {"status": answer.status_code, "id": out.get("id"), "error": out.get("error"),
            "errorCode": (out.get("details") or {}).get("errorCode"),
            "parameter": (out.get("details") or {}).get("parameter")}

first = call("POST", "/listing/list-company", company("a-" + tag))
second = call("POST", "/listing/list-company", company("b-" + tag))
answers = {"badField": call("POST", "/listing/list-company", company("c-" + tag, 7)),
           "notJson": call("POST", "/listing/list-company", "not json"),
           "badParameter": call("GET", "/listing/find-companies?page=two"),
           "unknownParameter": call("GET", "/listing/find-companies?district=ML")}
finished = spans.get_finished_spans()

def span(name):
    return [{"kind": s.kind.name, "status": s.status.status_code.name, "attributes": dict(s.attributes)}
            for s in finished if s.name == name]

shown = []
for rm in reader.get_metrics_data().resource_metrics:
    for sm in rm.scope_metrics:
        for m in sm.metrics:
            points = sorted(({"labels": dict(p.attributes),
                              "value": p.value if hasattr(p, "value") else p.count} for p in m.data.data_points),
                            key=lambda p: json.dumps(p["labels"], sort_keys=True))
            shown.append({"name": m.name, "unit": m.unit, "points": points})
print("RESULT" + json.dumps({"ids": [first["id"], second["id"]], "answers": answers,
                             "spanNames": sorted({s.name for s in finished}),
                             "server": span("HTTP POST /listing/list-company"), "routed": span("router.route"),
                             "store": span(STORE_SPAN), "metrics": sorted(shown, key=lambda m: m["name"])}))
'''

TARGETS = [pytest.param(ADAPTERS[0], "postgresql", marks=support.needs_pg, id="postgres"),
           pytest.param(ADAPTERS[1], "eventsourcingdb", marks=support.needs_esdb, id="esdb")]


@pytest.mark.parametrize(("adapter", "store"), TARGETS)
def test_span_and_metric_names_a_refused_400_inside_router_route_and_query_codes(tmp_path, adapter, store):
    # catches a PG append without its store span, input refused in the view before the router (no
    # failed route), a query refusal answered as a successful route, and the scope of another generator
    app = support.write(tmp_path, support.files(adapter, "directory"))
    done = support.run_driver(app, _DRIVER.replace("STORE_SPAN", repr(f"{store}.writeEvents")),
                              {**support.store_env(adapter), "APP_ROLE": "api"}, timeout=180)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-2000:] + done.stderr[-3000:]
    out = json.loads(line[len("RESULT"):])
    assert out["answers"] == {
        "badField": {"status": 400, "id": None, "error": "INVALID_INPUT", "errorCode": "INVALID_INPUT",
                     "parameter": None},
        "notJson": {"status": 400, "id": None, "error": "INVALID_INPUT", "errorCode": "INVALID_BODY", "parameter": None},
        "badParameter": {"status": 400, "id": None, "error": "INVALID_INPUT", "errorCode": "INVALID_PARAMETER",
                         "parameter": "page"},
        "unknownParameter": {"status": 400, "id": None, "error": "INVALID_INPUT", "errorCode": "UNKNOWN_PARAMETER",
                             "parameter": "district"},
    }
    assert out["spanNames"] == sorted(["HTTP GET /listing/find-companies", "HTTP POST /listing/list-company",
                                       "router.route", f"{store}.writeEvents"])

    def server(status):
        return {"kind": "SERVER", "status": "ERROR" if status >= 400 else "UNSET",
                "attributes": {"http.method": "POST", "url.path": "/listing/list-company",
                               "http.target": "http://testserver/listing/list-company", "http.status_code": status}}

    assert all(isinstance(s["attributes"].pop("correlation_id"), str) for s in out["server"] + out["routed"])
    assert out["server"] == [server(200), server(200), server(400), server(400)]

    def routed(router, message_type, error):
        return {"kind": "INTERNAL", "status": "ERROR" if error else "UNSET",
                "attributes": {"messaging.system": "nimbusRouter", "messaging.router_name": router,
                               "messaging.operation": "route", "messaging.destination": message_type}}

    command, query = "directory.company.list-company", "directory.listing.find-companies"
    # the body that is not JSON never reaches the router; every other refusal is a failed route
    assert out["routed"] == [routed("commandRouter", command, False), routed("commandRouter", command, False),
                             routed("commandRouter", command, True), routed("queryRouter", query, True),
                             routed("queryRouter", query, True)]
    write = {"kind": "CLIENT", "status": "UNSET", "attributes": {"db.system": store, "db.operation": "writeEvents"}}
    assert out["store"] == [write, write]
    metrics = [{**m, "points": m["points"] if m["name"].endswith("_total")
                else [{**p, "value": "n"} for p in m["points"]]} for m in out["metrics"]]
    assert metrics == [
        {"name": f"{store}_event_size_bytes", "unit": "By", "points": [{"labels": {}, "value": "n"}]},
        {"name": f"{store}_operation_duration_seconds", "unit": "s",
         "points": [{"labels": {"operation": "writeEvents"}, "value": "n"}]},
        {"name": f"{store}_operation_total", "unit": "",
         "points": [{"labels": {"operation": "writeEvents", "status": "success"}, "value": 2}]},
        {"name": "router_messages_routed_total", "unit": "", "points": [
            {"labels": {"router_name": "commandRouter", "message_type": command, "status": "error"}, "value": 1},
            {"labels": {"router_name": "commandRouter", "message_type": command, "status": "success"}, "value": 2},
            {"labels": {"router_name": "queryRouter", "message_type": query, "status": "error"}, "value": 2}]},
        {"name": "router_routing_duration_seconds", "unit": "s", "points": [
            {"labels": {"router_name": "commandRouter", "message_type": command}, "value": "n"},
            {"labels": {"router_name": "queryRouter", "message_type": query}, "value": "n"}]},
    ]


def test_the_scope_names_this_generator_never_another():
    files = support.files(ADAPTERS[0], "library")
    assert 'get_tracer("nimbus")' not in files["shared/otel.py"] and 'get_meter("nimbus")' not in files["shared/otel.py"]
    assert all('"nimbus"' not in text for path, text in files.items() if path.endswith(".py"))
