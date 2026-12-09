"""Copied into a generated app under test as `telemetry.py`: spans and metrics stay in memory."""

from __future__ import annotations

from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

_exported = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(_exported))
trace.set_tracer_provider(_provider)
_reader = InMemoryMetricReader()
metrics.set_meter_provider(MeterProvider(metric_readers=[_reader]))


def spans(name: str | None = None) -> list[dict]:
    """The finished spans, oldest first."""
    return [{"name": s.name, "kind": s.kind.name, "error": s.status.status_code.name == "ERROR", "attributes": dict(s.attributes)}
            for s in _exported.get_finished_spans() if name is None or s.name == name]


def measured() -> list[dict]:
    """Every metric with its points: the value of a counter, the number of records of a histogram."""
    data = _reader.get_metrics_data()
    found = [{"name": m.name, "unit": m.unit,
              "points": sorted(({"labels": dict(p.attributes), "value": getattr(p, "value", None) if hasattr(p, "value") else p.count}
                                for p in m.data.data_points), key=lambda p: sorted(p["labels"].items()))}
             for resource in (data.resource_metrics if data else []) for scope in resource.scope_metrics for m in scope.metrics]
    return sorted(found, key=lambda m: m["name"])
