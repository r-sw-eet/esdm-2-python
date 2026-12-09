"""Fixed (model-independent) files of the Django app, shared by both event stores.

These carry no per-model variation, so they are stored verbatim rather than
built from the model. Emitters for the model-driven files live in `adapter.py`.
Stored with single-quoted triple strings because the emitted code itself uses
double-quoted docstrings.
"""

from __future__ import annotations

WSGI = '''import os

from django.core.wsgi import get_wsgi_application
from django.urls import get_resolver

from shared import otel

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
otel.register()

application = get_wsgi_application()

# Django imports the URLconf (every view and the store client) on a worker's first request:
# about half a second each, so a burst onto fresh workers waited on it. Each worker pays it at boot.
get_resolver().url_patterns
'''


MANAGE = '''#!/usr/bin/env python
import os
import sys


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
'''


CORS = '''"""CORS for a domain console on another origin (1003 §5): it drives the whole surface, domain routes
and `/_dev/*`. Only with DEV_CONSOLE=true."""

from __future__ import annotations

from django.conf import settings
from django.core.exceptions import MiddlewareNotUsed
from django.http import HttpResponse


class CorsMiddleware:
    def __init__(self, get_response):
        if not settings.DEV_CONSOLE:
            raise MiddlewareNotUsed
        self.get_response = get_response

    def __call__(self, request):
        if request.method == "OPTIONS":
            response = HttpResponse(status=204)
        else:
            response = self.get_response(request)
        response["Access-Control-Allow-Origin"] = "*"
        response["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response["Access-Control-Allow-Headers"] = "Content-Type"
        return response
'''


DEV_URLS = '''from django.urls import path

from dev import views

urlpatterns = [
    path("catalog", views.dev_catalog, name="dev_catalog"),
    path("bpmn", views.dev_bpmn, name="dev_bpmn"),
    path("events", views.dev_events, name="dev_events"),
]
'''


CONFTEST = '''import sys
from pathlib import Path

# make the app packages (tasks, shared, ...) importable when running pytest
sys.path.insert(0, str(Path(__file__).resolve().parent))
'''


PYTEST_INI = '''[pytest]
testpaths = tests
'''


ERRORS = '''"""The 1003 error envelope and its codes (proposal 1001 M4): one constructor per code, the
predicates every reaction asks (`is_transient`, `is_refusal`, `is_misconfigured`) and `to_http`."""

from __future__ import annotations

import logging
from http import HTTPStatus

from django.core.exceptions import SuspiciousOperation
from django.http import JsonResponse

from shared.inputs import BadInput, BodyTooLarge, TooLarge


class DomainViolation(RuntimeError):
    """Base for domain-rule violations (state machine + guards)."""

    error_code = "DOMAIN_VIOLATION"

    def details(self) -> dict:
        return {"errorCode": self.error_code}


class IllegalTransition(DomainViolation):
    """A command was issued from a state the aggregate does not admit it from (0001)."""

    error_code = "ILLEGAL_TRANSITION"

    def __init__(self, command: str, state: str) -> None:
        self.command = command
        self.state = state or "undefined"
        super().__init__(f'{command} is not allowed while "{self.state}"')

    def details(self) -> dict:
        return {"errorCode": self.error_code, "command": self.command}


class GuardViolation(DomainViolation):
    """A command precondition (FEEL guard) was not met (0002)."""

    error_code = "GUARD_VIOLATION"

    def __init__(self, command: str, requirement: str) -> None:
        self.command = command
        self.requirement = requirement
        super().__init__(f"{command} requires: {requirement}")

    def details(self) -> dict:
        return {"errorCode": self.error_code, "command": self.command}


class InvariantViolation(DomainViolation):
    """The write would break an invariant of its aggregate (0002) or of a consistency boundary (0007)."""

    error_code = "INVARIANT_VIOLATION"

    def __init__(self, command: str, invariant: str, boundary: str | None = None) -> None:
        self.command = command
        self.invariant = invariant
        self.boundary = boundary
        super().__init__(f"{command} breaks {invariant}" + ("" if boundary is None else f" of {boundary}"))

    def details(self) -> dict:
        return {"errorCode": self.error_code, "command": self.command,
                **({} if self.boundary is None else {"boundary": self.boundary}), "invariant": self.invariant}


class ConcurrencyConflict(DomainViolation):
    """Another write moved the subject between this command's read and its append, MUTATE_ATTEMPTS times."""

    error_code = "CONCURRENCY_CONFLICT"

    def __init__(self, command: str, attempts: int) -> None:
        self.command = command
        super().__init__(f"{command} lost {attempts} concurrent writes")

    def details(self) -> dict:
        return {"errorCode": self.error_code, "command": self.command}


class SubjectNotPristine(DomainViolation):
    """A create on a subject that already has events: the family answer on every store."""

    error_code = "SUBJECT_NOT_PRISTINE"

    def __init__(self, subject: str) -> None:
        self.subject = subject
        super().__init__(f"Subject {subject} already has events")


class InvalidId(DomainViolation):
    """An identity the event store cannot hold as a subject: refused before anything is stored."""

    error_code = "INVALID_ID"
    status = 400

    def __init__(self, message: str) -> None:
        super().__init__(message)


class EventSchemaMismatch(DomainViolation):
    """An event payload its own readers would refuse: refused before anything is stored."""

    error_code = "SCHEMA_MISMATCH"
    status = 400

    def __init__(self, event_type: str, where: str) -> None:
        self.event_type = event_type
        super().__init__(f"{event_type}: {where}")


def subject_not_pristine(subject: str) -> SubjectNotPristine:
    return SubjectNotPristine(subject)


def concurrency_conflict(command: str, attempts: int) -> ConcurrencyConflict:
    return ConcurrencyConflict(command, attempts)


def illegal_transition(command: str, state: str | None) -> IllegalTransition:
    return IllegalTransition(command, state or "undefined")


def guard_violation(command: str, requirement: str) -> GuardViolation:
    return GuardViolation(command, requirement)


def invariant_violation(command: str, invariant: str, boundary: str | None = None) -> InvariantViolation:
    return InvariantViolation(command, invariant, boundary)


def invalid_id() -> InvalidId:
    return InvalidId("The id may only hold ASCII letters, digits, underscore and hyphen")


def id_too_long(limit: int) -> InvalidId:
    """A caller's identity beyond the limit; a longer one from an older release can still be addressed."""
    return InvalidId(f"The id may have at most {limit} characters")


def body_too_large(limit: int) -> BodyTooLarge:
    return BodyTooLarge(limit)


def invalid_input(message: str, issues: list[dict] | None = None) -> BadInput:
    return BadInput(message, issues)


class Unauthorized(RuntimeError):
    """A webhook call whose token does not fit (0010 section 4)."""

    def __init__(self) -> None:
        super().__init__("bad or missing token")


def unauthorized() -> Unauthorized:
    return Unauthorized()


class NotFound(RuntimeError):
    """A path the app does not have; the answer does not repeat it."""

    def __init__(self) -> None:
        super().__init__("There is nothing at this path")


def not_found() -> NotFound:
    return NotFound()


def is_transient(error: BaseException) -> bool:
    """A lost race or an unreachable store: a later attempt gets past it."""
    from shared.cursor import rule

    return rule.classify(error) == rule.TRANSIENT


def is_refusal(error: BaseException) -> bool:
    """The domain said no: final, the reaction is done."""
    from shared.cursor import rule

    return rule.classify(error) == rule.REFUSAL


def is_misconfigured(error: BaseException) -> bool:
    """A store refused this app's settings (1002 §11): never transient."""
    from shared.cursor import rule

    return rule.configuration(error)


def _envelope(error: str, message: str, details: dict) -> dict:
    return {"error": error, "message": message, "details": details}


def to_http(error: BaseException) -> tuple[int, dict]:
    """The status and the 1003 body a caller gets; what an unknown error says stays in the log."""
    if isinstance(error, BadInput):
        return 400, _envelope("INVALID_INPUT", str(error), error.details())
    if isinstance(error, DomainViolation):
        status = getattr(error, "status", 409)
        return status, _envelope("INVALID_INPUT" if status == 400 else "CONFLICT", str(error), error.details())
    if isinstance(error, TooLarge):
        text = str(error) if isinstance(error, BodyTooLarge) else "An event of this command is larger than the event store accepts"
        return 413, _envelope("BODY_TOO_LARGE", text, {"errorCode": "BODY_TOO_LARGE"})
    if isinstance(error, NotFound):
        return 404, _envelope("NOT_FOUND", str(error), {"errorCode": "NOT_FOUND"})
    if isinstance(error, Unauthorized):
        return 401, _envelope("UNAUTHORIZED", str(error), {"errorCode": "UNAUTHORIZED"})
    if isinstance(error, SuspiciousOperation):  # the framework refuses the request itself
        return 400, _envelope("BAD_REQUEST", "Bad request", {"errorCode": type(error).__name__})
    # a store that cannot answer in time fails the request as unavailable, never as a bare 500 (1002 section 10)
    if is_transient(error):
        return 503, _envelope("SERVICE_UNAVAILABLE", "A store gave no answer in time", {"errorCode": "STORE_UNAVAILABLE"})
    return 500, _envelope("INTERNAL_SERVER_ERROR", "Internal server error", {"errorCode": "INTERNAL_SERVER_ERROR"})


def answer(request, error: BaseException) -> JsonResponse:
    from shared.cursor import rule

    status, body = to_http(error)
    if status == 500:
        logging.getLogger("django.request").critical("Unanswered error on %s", request.path, exc_info=error)
    if status == 503:
        logging.getLogger("http").error("a store gave no answer on %s: %s", request.path, rule.describe(error))
    response = JsonResponse(body, status=status)
    if isinstance(error, BodyTooLarge):
        response._resource_closers.append(error.drain)
    return response


class JsonErrors:
    """Middleware: an error no route answers is still a JSON answer in the 1003 envelope, never an HTML page."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.status_code < 400 or response.get("Content-Type", "").startswith("application/json"):
            return response
        kind = HTTPStatus(response.status_code)
        if kind in (HTTPStatus.NOT_FOUND, HTTPStatus.METHOD_NOT_ALLOWED):  # a known path with another method too
            return JsonResponse(to_http(not_found())[1], status=404)
        return JsonResponse(_envelope(kind.name, kind.phrase, {"errorCode": kind.name}), status=kind.value)

    def process_exception(self, request, exception):
        return answer(request, exception)
'''

DEV_VIEWS_TAIL = '''
_LIMIT = 50


def dev_catalog(request):
    return HttpResponse((_HERE / "catalog.json").read_bytes(), content_type="application/json")


def dev_bpmn(request):
    return HttpResponse((_HERE / "source.bpmn").read_bytes(), content_type="application/xml")


def dev_events(request):
    rows: list[dict] = []
    for event in store.recent(_LIMIT):  # newest first (1003 §4)
        segments = [s for s in event.subject.split("/") if s]
        aggregate, name = _EVENTS.get(event.type, (segments[0] if segments else "", event.type))
        rows.append({
            "id": event.id,
            "aggregate": aggregate,
            "aggregate_id": segments[-1] if segments else "",
            "playhead": event.playhead,  # None where the store keeps no per-subject playhead
            "event": name,
            "payload": event.data,
            "recorded_on": event.time,
        })
    return JsonResponse(rows, safe=False)'''

# 1001 M2: the one place commands are written, over the event store port.
WRITE = '''"""Command handling (proposal 1001 M2): `create`, `mutate` and `mutate_checked` over the
event store port. A mutate's decision holds only on the subject version it read: a write in
between means loading and deciding again, at most MUTATE_ATTEMPTS times. A command a reaction sends
carries its cause, so handled again it finds its effect already stored and writes nothing."""

from __future__ import annotations

import random
import re
import time

from shared import inputs, reaction, store, values
from shared.errors import (DomainViolation, concurrency_conflict, id_too_long, illegal_transition, invalid_id,
                           subject_not_pristine)

MUTATE_ATTEMPTS = 3
# the subject segment alphabet EventSourcingDB accepts, one alphabet on every target
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]+")
# below what every store takes in a subject and an index
MAX_ID_LENGTH = 200


def backoff(attempt: int) -> float:
    """A jittered pause before deciding again, so racing writers do not collide in lockstep."""
    return (attempt * 5 + random.randrange(10)) / 1000


def at_door(rules: dict, open_fields: tuple, data: dict) -> dict:
    """What a command from outside (HTTP, a webhook) must hold beyond its types, its date-times in UTC. A
    reaction sends what is already stored, so its commands never pass here."""
    issues = [((name,), message) for name in open_fields
              if name in data and (message := values.unkept(data[name])) is not None]
    judged = values.judge({"properties": rules}, data, (), issues)
    if issues:
        raise inputs.refused(issues)
    return judged


def _is_safe(identity) -> bool:
    return isinstance(identity, str) and _SAFE_ID.fullmatch(identity) is not None


def assert_safe_id(identity, door: bool = False) -> None:
    """A caller's identity is a JSON string of that alphabet; null is a value of the wrong kind. A reaction may
    pass on the id of an aggregate from before the limit."""
    if not _is_safe(identity):
        raise invalid_id()
    if door and len(identity) > MAX_ID_LENGTH:
        raise id_too_long(MAX_ID_LENGTH)


def minted_id() -> str:
    return reaction.minted_id()


def new_identity(data: dict, field: str, door: bool = False) -> str:
    """The identity of a create: the one the caller sent, and only an absent one is minted."""
    if field not in data:
        return minted_id()
    assert_safe_id(data[field], door)
    return data[field]


def subject_id(command: str, identity) -> str:
    """The identity a mutate reads its subject by: no subject has an unsafe one, so it is unknown."""
    if not _is_safe(identity):
        raise illegal_transition(command, None)
    return identity


def replayed(loaded) -> bool:
    """Whether the reaction in flight already wrote one of the subject's events."""
    cause = reaction.cause()
    return cause is not None and cause in loaded.causations


def _done_before(subject: str) -> bool:
    """A create of the reaction in flight that already took effect: its own event is part of the state by
    then, so no rule judges it again."""
    return reaction.cause() is not None and replayed(store.load(subject))


def create(command: str, subject: str, decide, result):
    """Append to a subject without events; a taken subject answers SUBJECT_NOT_PRISTINE,
    unless the reaction in flight took it itself (then the first answer stands)."""
    try:
        store.append(subject, decide(), [store.is_subject_pristine(subject)], causation=reaction.cause())
    except store.PreconditionFailed:
        if _done_before(subject):
            return result
        raise subject_not_pristine(subject) from None
    except DomainViolation:
        if _done_before(subject):
            return result
        raise
    return result


def _loaded(command: str, subject: str):
    """The subject a mutate decides on; None when the reaction in flight already changed it."""
    loaded = store.load(subject)
    if replayed(loaded):
        return None
    if loaded.version is None:
        raise illegal_transition(command, None)
    return loaded


def mutate(command: str, subject: str, fold, decide, result=None):
    """Load, fold, decide and append on the version read; CONCURRENCY_CONFLICT after MUTATE_ATTEMPTS lost races."""
    for attempt in range(1, MUTATE_ATTEMPTS + 1):
        loaded = _loaded(command, subject)
        if loaded is None:
            return result
        events = decide(fold(loaded.events))
        try:
            store.append(subject, events, [store.is_subject_on_version(subject, loaded.version)], causation=reaction.cause())
            return result
        except store.PreconditionFailed:
            if attempt < MUTATE_ATTEMPTS:
                time.sleep(backoff(attempt))
    raise concurrency_conflict(command, MUTATE_ATTEMPTS)
'''

# Emitted into shared/write.py when the model has dynamic consistency boundaries (0007).
WRITE_CHECKED = '''

# How often a write that lost a race on a boundary is decided: the losers of a busy one get their turn.
BOUNDARY_ATTEMPTS = 16
BOUNDARY_PAUSE_MS = 25
BOUNDARY_MAX_PAUSE_MS = 1000


def boundary_pause(attempt: int) -> float:
    """A random part of a window that doubles with every attempt, so many writers of one instance spread out."""
    return random.random() * min(BOUNDARY_MAX_PAUSE_MS, BOUNDARY_PAUSE_MS * 2 ** (attempt - 1)) / 1000


def mutate_checked(command: str, subject: str, fold, decide, result=None, creates: bool = False, bound: tuple | None = None,
                   allowed: dict | None = None):
    """`mutate` (or a create) that also keeps every boundary instance its events touch and the one it is bound to
    (0007 section 4): one read and one store guard for all of them; a lost race decides again."""
    from shared import boundaries

    end, attempt = time.monotonic() + store.WRITE_DEADLINE_MS / 1000, 0
    while True:
        attempt += 1
        loaded = None if creates else _loaded(command, subject)
        if loaded is None and not creates:
            return result
        instances: list = []
        try:
            events = decide(fold([] if loaded is None else loaded.events))
            new = [(event.type, event.data) for event in events]
            instances = boundaries.plan(new, None if bound is None else boundaries.bound(*bound))
            preconditions = [store.is_subject_pristine(subject) if loaded is None
                             else store.is_subject_on_version(subject, loaded.version)]
            if instances:
                preconditions.append(store.guard(instances, _judge(command, instances, new, allowed or {})))
            store.append(subject, events, preconditions, causation=reaction.cause())
            return result
        except store.PreconditionFailed:
            if creates and (taken := store.load(subject)).version is not None:
                if replayed(taken):
                    return result
                raise subject_not_pristine(subject) from None
        except DomainViolation:
            if creates and _done_before(subject):
                return result
            raise
        if attempt >= (BOUNDARY_ATTEMPTS if instances else MUTATE_ATTEMPTS) or time.monotonic() > end:
            raise boundaries.refuse(command, instances[-1], None, attempt) if instances else concurrency_conflict(command, attempt)
        time.sleep(boundary_pause(attempt))


def _judge(command: str, instances: list, new: list, allowed: dict):
    from shared import boundaries

    def judge(stored: list) -> None:
        for found in instances:
            broken = boundaries.check(found, stored, new, allowed.get(found.boundary.name, ()))
            if broken is not None:
                raise boundaries.refuse(command, found, broken)

    return judge
'''

# Emitted into policies.py: what every policy does with an event (1001 M10).
REACT = '''

def _react(policy: str, subscription: str, constraints: list, commands, event) -> None:
    data = decoded(event)
    broken = next((name for name, holds in constraints if not holds(data)), None)
    if broken is not None:
        log.info("policy %s: event %s skipped, %s does not hold, the reaction is done", policy, event.id, broken)
        return
    for index, (name, send, fields) in enumerate(commands(event, data)):
        cause = reaction.causation_id(subscription, event.id, index)
        try:
            with reaction.caused_by(cause):
                send(fields)
        except Exception as error:
            if not is_refusal(error):
                raise
            log.warning("policy %s: %s %s refused (%s)", policy, name, cause, error)
'''

# __IMPORTS__, __SENDERS__, __IDS__ are filled per model
WORKERS = '''"""The worker side of the app (proposal 1001 M11, M16): the process managers (0006) over their
instances in MongoDB, and the event handlers that call external systems (0010). Runs in the worker
role, after the commit, never inside a request's write."""

from __future__ import annotations

from shared import feed, keyed, reaction
from shared.events import decoded
from shared.mongo import get_db
from shared.runtime import get_app
__IMPORTS__

# the commands a process manager sends, by their CloudEvents type
SENDERS = {
__SENDERS__
}
# handler name -> its subscription
HANDLER_IDS = __IDS__


def send(entry: dict) -> None:
    """One command through the same application service as an HTTP request (0006 section 6); sent
    again after a crash, it has no second effect."""
    with reaction.caused_by(entry["id"]):
        SENDERS[entry["type"]](get_app(), entry["data"])


__MANAGERS__


def process_subscription(manager) -> feed.Subscription:
    def item(event) -> dict:
        return {"id": str(event.id), "position": event.position, "type": event.type, "data": decoded(event),
                "time": event.time}

    def key(event):
        # before the payload is checked: an event of an older model without the field belongs to nobody
        if isinstance(event.data, dict) and manager.key({"type": event.type, "data": event.data}) is None:
            feed.log.warning("%s: event %s (%s) has no %s, it belongs to no instance", manager.id, event.id, event.type,
                             manager.definition.correlation)
            return keyed.SKIP
        return f"instance:{manager.key(item(event))}"

    return feed.Subscription(manager.id, frozenset(manager.definition.feed), lambda event: manager.handle(item(event)), key)


def handler_subscription(handler: dict) -> feed.Subscription:
    sid = HANDLER_IDS[handler["name"]]

    def handle(event) -> None:
        external.handle(handler, decoded(event), str(event.id), lambda index: reaction.causation_id(sid, event.id, index))

    def key(event):
        decoded(event)
        return event.subject

    # the cursor moves only past a call that succeeded or halted; a call sent again carries the same
    # idempotency key, so the receiver drops the copy (0010, 1002)
    return feed.Subscription(sid, frozenset(handler["events"]), handle, key)


SUBSCRIPTIONS = [process_subscription(m) for m in PROCESS_MANAGERS] + [handler_subscription(h) for h in HANDLERS]


def seen(fingerprint: str) -> dict | None:
    row = get_db()["inbound_calls"].find_one({"_id": fingerprint})
    return row["answer"] if row else None


def remember(fingerprint: str, answer: dict) -> None:
    get_db()["inbound_calls"].update_one({"_id": fingerprint}, {"$setOnInsert": {"answer": answer}}, upsert=True)
'''


OTEL = '''\"\"\"OpenTelemetry under the family's telemetry contract: the server span of every request, a
`router.route` span with the router metrics for every routed command and query (HTTP, policy and
process manager), and one `<store>.writeEvents` span with the store metrics per append. Nothing
else is traced. The SDK is registered only when OTEL_EXPORTER_OTLP_ENDPOINT is set (e.g.
http://lgtm:4318); without it every span and metric is a no-op.\"\"\"

from __future__ import annotations

import contextlib
import contextvars
import functools
import logging
import os
import re
import time

from opentelemetry import metrics, propagate, trace
from opentelemetry.trace import SpanKind, Status, StatusCode

EXPORT_INTERVAL_MS = 10_000
SERVICE_NAME = "__SERVICE__"
SCOPE = "esdm2python"
# the first one that counts names the correlation of a request: visible ASCII, at most 200 characters
CORRELATION_HEADERS = ("x-correlation-id", "x-request-id", "request-id")
_CORRELATES = re.compile("[!-~]{1,200}")

log = logging.getLogger("telemetry")
tracer = trace.get_tracer(SCOPE)
meter = metrics.get_meter(SCOPE)
_ROUTED = meter.create_counter("router_messages_routed_total", description="Total number of messages routed")
_ROUTING = meter.create_histogram("router_routing_duration_seconds", unit="s",
                                  description="Duration of message routing in seconds")
_STORE_METRICS: dict = {}
_CORRELATION: contextvars.ContextVar = contextvars.ContextVar("correlation", default=None)
# the message being routed on this thread: its handler routes it once, not again
_ROUTING_NOW: contextvars.ContextVar = contextvars.ContextVar("routing", default=None)
_registered = False


def register() -> None:
    \"\"\"Register the SDK once per process; a server worker imports the app after its fork.\"\"\"
    global _registered
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").rstrip("/")
    if _registered or not endpoint:
        return
    _registered = True
    try:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        resource = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME") or SERVICE_NAME})
        spans = TracerProvider(resource=resource)
        spans.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint + "/v1/traces")))
        trace.set_tracer_provider(spans)
        reader = PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=endpoint + "/v1/metrics"),
                                               export_interval_millis=EXPORT_INTERVAL_MS)
        metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))
        log.info("OpenTelemetry SDK registered, exporting to %s", endpoint)
    except Exception as error:  # telemetry must never take the app down
        log.warning("OpenTelemetry setup failed, the app runs without it (%s)", error)


def failed(span, error: BaseException) -> None:
    span.set_status(Status(StatusCode.ERROR, str(error)))
    span.record_exception(error)


def correlation_id() -> str | None:
    \"\"\"The correlation id of the request or routed message on this thread, None outside one.\"\"\"
    return _CORRELATION.get()


@contextlib.contextmanager
def correlated(correlation: str):
    token = _CORRELATION.set(correlation)
    try:
        yield
    finally:
        _CORRELATION.reset(token)


def route(router: str, message_type: str, handle, *args, **kwargs):
    \"\"\"`handle(*args, **kwargs)` as one routed message: a `router.route` span and the router
    metrics; any error it raises (an input refusal included) is a failed route.\"\"\"
    if _ROUTING_NOW.get() == (router, message_type):
        return handle(*args, **kwargs)
    from shared import reaction

    # a reaction's command carries its own id, never the one of the event it answers
    correlation = correlation_id() or reaction.cause() or reaction.ulid()
    started = time.perf_counter()
    labels = {"router_name": router, "message_type": message_type}
    attributes = {"messaging.system": "nimbusRouter", "messaging.router_name": router,
                  "messaging.operation": "route", "messaging.destination": message_type,
                  "correlation_id": correlation}
    routing = _ROUTING_NOW.set((router, message_type))
    try:
        with (correlated(correlation),
              tracer.start_as_current_span("router.route", kind=SpanKind.INTERNAL, attributes=attributes,
                                           record_exception=False, set_status_on_exception=False) as span):
            try:
                result = handle(*args, **kwargs)
            except BaseException as error:
                _ROUTED.add(1, labels | {"status": "error"})
                _ROUTING.record(time.perf_counter() - started, labels)
                failed(span, error)
                raise
    finally:
        _ROUTING_NOW.reset(routing)
    _ROUTED.add(1, labels | {"status": "success"})
    _ROUTING.record(time.perf_counter() - started, labels)
    return result


def routed(router: str, message_type: str):
    \"\"\"A command method of the application service as one routed message.\"\"\"

    def wrap(handle):
        @functools.wraps(handle)
        def traced(*args, **kwargs):
            return route(router, message_type, handle, *args, **kwargs)

        return traced

    return wrap


def _store_metrics(system: str) -> tuple:
    found = _STORE_METRICS.get(system)
    if found is None:
        found = _STORE_METRICS[system] = (
            meter.create_counter(f"{system}_operation_total", description=f"Total number of {system} operations"),
            meter.create_histogram(f"{system}_operation_duration_seconds", unit="s",
                                   description=f"Duration of {system} operations in seconds"),
            meter.create_histogram(f"{system}_event_size_bytes", unit="By",
                                   description=f"Size of events written to {system} in bytes"))
    return found


@contextlib.contextmanager
def write_events(system: str, sizes: list[int]):
    \"\"\"One append to the event store `system` (`eventsourcingdb`, `postgresql`): a CLIENT span
    `<system>.writeEvents`, failed when the append fails (a lost race too), and the store metrics.\"\"\"
    total, duration, size = _store_metrics(system)
    for bytes_ in sizes:
        size.record(bytes_)
    started, status = time.perf_counter(), "success"
    with tracer.start_as_current_span(f"{system}.writeEvents", kind=SpanKind.CLIENT,
                                      attributes={"db.system": system, "db.operation": "writeEvents"},
                                      record_exception=False, set_status_on_exception=False) as span:
        try:
            yield span
        except BaseException as error:
            status = "error"
            failed(span, error)
            raise
        finally:
            total.add(1, {"operation": "writeEvents", "status": status})
            duration.record(time.perf_counter() - started, {"operation": "writeEvents"})


class Tracing:
    \"\"\"Django middleware: one server span per request, its parent taken from an incoming traceparent.\"\"\"

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        from shared import reaction

        given = (request.headers.get(name, "") for name in CORRELATION_HEADERS)
        correlation = next((value for value in given if _CORRELATES.fullmatch(value)), None) or reaction.ulid()
        attributes = {"http.method": request.method, "url.path": request.path,
                      "http.target": request.path, "correlation_id": correlation}
        with (correlated(correlation),
              tracer.start_as_current_span(f"HTTP {request.method} {request.path}",
                                           context=propagate.extract(request.headers), kind=SpanKind.SERVER,
                                           attributes=attributes, record_exception=False,
                                           set_status_on_exception=False) as span):
            try:
                response = self.get_response(request)
            except BaseException as error:
                failed(span, error)
                raise
            span.set_attribute("http.status_code", response.status_code)
            if response.status_code >= 400:
                span.set_status(Status(StatusCode.ERROR))
            response["x-correlation-id"] = correlation
            return response
'''
