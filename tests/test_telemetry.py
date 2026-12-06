"""OpenTelemetry under the family contract: with OTEL_EXPORTER_OTLP_ENDPOINT set, the app exports over
OTLP/HTTP the server span of each request (`HTTP <METHOD> <path>`, its parent taken from an
incoming traceparent), a `router.route` span with the router metrics for every command and query,
and per append a `<store>.writeEvents` span with the store metrics; metrics every
10 s. Without the variable nothing is registered. A stand-in collector takes the exports."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import support
from esdm2python.adapters.django import DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter
from support_c import run_app_driver

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"

DRIVER = r'''
import json
import config.wsgi  # noqa: F401  (the served app registers the SDK on import)
from django.test import Client
from opentelemetry import metrics, trace

client = Client()
body = {"titleId": "t1", "title": "Momo", "authors": "Ende", "subjects": [], "genre": "roman", "branch": "mitte",
        "lat": 0.0, "lng": 0.0, "inventoryNumber": "i1", "shelfMark": "x"}
added = client.post("/circulation/add-copy", data=json.dumps(body), content_type="application/json",
                    HTTP_TRACEPARENT="00-TRACE_ID-00f067aa0ba902b7-01")
searched = client.get("/circulation/search-catalog")
trace.get_tracer_provider().force_flush()
metrics.get_meter_provider().force_flush()
reader = metrics.get_meter_provider()._sdk_config.metric_readers[0]
print(json.dumps({"status": [added.status_code, searched.status_code], "interval": reader._export_interval_millis}))
'''


@pytest.fixture()
def collector():
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    spans, metrics = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/v1/traces":
                request = ExportTraceServiceRequest.FromString(raw)
                spans.extend((scope.scope.name, span) for rs in request.resource_spans for scope in rs.scope_spans
                             for span in scope.spans)
            elif self.path == "/v1/metrics":
                request = ExportMetricsServiceRequest.FromString(raw)
                metrics.extend((scope.scope.name, metric.name) for rm in request.resource_metrics
                               for scope in rm.scope_metrics for metric in scope.metrics)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/", spans, metrics
    server.shutdown()


def _attributes(span) -> dict:
    return {a.key: getattr(a.value, a.value.WhichOneof("value")) for a in span.attributes}


@pytest.mark.parametrize("adapter", [pytest.param(DjangoEventSourcingAdapter, marks=support.needs_pg),
                                     pytest.param(DjangoEventSourcingDbAdapter, marks=support.needs_esdb)])
def test_the_app_exports_the_family_spans_and_metrics(tmp_path, adapter, collector, monkeypatch):
    endpoint, spans, metrics = collector
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    out = run_app_driver(tmp_path, adapter, DRIVER.replace("TRACE_ID", TRACE_ID))
    assert out == {"status": [200, 200], "interval": 10_000}
    by_name = {}
    for scope, span in spans:
        by_name.setdefault(span.name, []).append((scope, span))
    [(scope, server)] = by_name["HTTP POST /circulation/add-copy"]
    assert scope == "esdm2python" and server.kind == server.SPAN_KIND_SERVER
    assert server.trace_id.hex() == TRACE_ID and server.parent_span_id.hex() == "00f067aa0ba902b7"
    assert _attributes(server) | {"http.target": None, "correlation_id": None} == {"correlation_id": None, "http.method": "POST", "url.path": "/circulation/add-copy",
                                                            "http.status_code": 200, "http.target": None}
    assert "HTTP GET /circulation/search-catalog" in by_name
    routed = {_attributes(span)["messaging.destination"]: (scope, span) for scope, span in by_name["router.route"]}
    scope, command = routed["library.copy.add-copy"]
    assert scope == "esdm2python" and command.kind == command.SPAN_KIND_INTERNAL
    assert command.parent_span_id == server.span_id
    assert isinstance(_attributes(command).pop("correlation_id"), str)
    assert _attributes(command) | {"correlation_id": None} == {"correlation_id": None, "messaging.system": "nimbusRouter", "messaging.router_name": "commandRouter",
                                    "messaging.operation": "route", "messaging.destination": "library.copy.add-copy"}
    assert _attributes(routed["library.circulation.search-catalog"][1])["messaging.router_name"] == "queryRouter"
    names = {name for _, name in metrics}
    assert {"router_messages_routed_total", "router_routing_duration_seconds"} <= names
    system = "eventsourcingdb" if adapter is DjangoEventSourcingDbAdapter else "postgresql"
    [(scope, write)] = by_name[f"{system}.writeEvents"]
    assert scope == "esdm2python" and write.kind == write.SPAN_KIND_CLIENT and write.parent_span_id == command.span_id
    assert _attributes(write) == {"db.system": system, "db.operation": "writeEvents"}
    assert {f"{system}_operation_total", f"{system}_operation_duration_seconds", f"{system}_event_size_bytes"} <= names


@pytest.mark.parametrize("adapter", support.ADAPTERS)
def test_without_an_endpoint_nothing_is_registered(tmp_path, adapter):
    app = support.write(tmp_path, support.files(adapter, "library"))
    done = support.run_driver(app, "import config.wsgi  # noqa: F401\nfrom opentelemetry import trace\n"
                                   "print(type(trace.get_tracer_provider()).__name__)\n",
                              {"OTEL_EXPORTER_OTLP_ENDPOINT": ""})
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().splitlines()[-1] == "ProxyTracerProvider"


@pytest.mark.parametrize("adapter", support.ADAPTERS)
def test_every_process_registers_and_the_image_carries_the_sdk(adapter):
    files = support.files(adapter, "library")
    assert "otel.register()" in files["config/wsgi.py"]
    assert "otel.register()" in files["shared/management/commands/worker.py"]
    requirements = files["requirements.txt"]
    assert all(name in requirements for name in ("opentelemetry-sdk", "opentelemetry-exporter-otlp-proto-http"))
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" in files[".env.example"]
