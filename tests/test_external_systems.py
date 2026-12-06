"""Proposal 0010: the wiring of the external-systems example, the emitted `shared/external.py`
against a local HTTP server, and the inbound route's token check. Each test names the wrong
implementation it catches."""

from __future__ import annotations

import hashlib
import hmac
import json
import socket
import threading
import time as time_module
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from esdm2python import external as x0010
from esdm2python.adapters.django.adapter import DjangoEventSourcingAdapter
from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from esdm2python.model import create_model, load_directory

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "external-systems"


def _model():
    model = create_model(load_directory(EXAMPLE / "model"))
    model.outbound, model.inbound, errors = x0010.load_wiring(EXAMPLE / "external-systems")
    assert errors == []
    return model


def _module(model):
    module = types.ModuleType("external")
    exec(compile(x0010.module_source(model), "external.py", "exec"), module.__dict__)
    return module


@pytest.fixture()
def mock():
    """First call to a path answers 500, the next 200; every request is kept."""
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
            self.send_response(500 if len(seen) == 1 else 200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()


def test_model_validates_with_the_retry_warning():
    model = _model()
    assert x0010.validate(model) == []
    assert any("W2" in w and "send-transactional-template" in w for w in x0010.warnings(model))


def test_handler_retries_a_failed_call_and_maps_the_body(mock, monkeypatch):
    # catches a failed call that is swallowed (no second attempt) and a body taken from the wrong side
    url, seen = mock
    monkeypatch.setenv("POSTBOX_BASE_URL", url)
    monkeypatch.setenv("POSTBOX_API_KEY", "k")
    module = _module(_model())
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    handler = module.HANDLERS[0]
    assert handler["delivery"] == "at-most-once" and handler["events"] == ["listed"]
    handler["run"]("listed", {"id": "com-1", "name": "Acme", "email": "welcome@acme.test"})
    assert [r["path"] for r in seen] == ["/smtp/email", "/smtp/email"]
    assert seen[1]["body"] == {"to": "welcome@acme.test", "templateId": 12}
    assert seen[1]["headers"]["api-key"] == "k"


def test_declared_retry_is_honoured(mock, monkeypatch):
    # catches a call that ignores retry.times and gives up after the first 500
    url, seen = mock
    monkeypatch.setenv("PSP_BASE_URL", url)
    module = _module(_model())
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    assert module.create_charge(command={"amount": 49, "currency": "EUR"}) == 200
    assert len(seen) == 2 and seen[1]["body"] == {"amount": 49, "currency": "EUR"}
    assert seen[1]["headers"]["authorization"].startswith("Bearer ")


def test_hmac_token(monkeypatch):
    # catches a route that accepts a missing or wrong signature, or signs something other than the raw body
    module = _module(_model())
    raw = b'{"paymentId": "com-1", "amount": 49}'
    good = hmac.new(b"s3", raw, hashlib.sha256).hexdigest()
    monkeypatch.setenv("PSP_WEBHOOK_SECRET", "s3")
    assert module.signature_ok("hmac", "PSP_WEBHOOK_SECRET", good, raw)
    assert module.signature_ok("hmac", "PSP_WEBHOOK_SECRET", "sha256=" + good, raw)
    assert not module.signature_ok("hmac", "PSP_WEBHOOK_SECRET", None, raw)
    assert not module.signature_ok("hmac", "PSP_WEBHOOK_SECRET", good, raw + b" ")
    monkeypatch.delenv("PSP_WEBHOOK_SECRET")
    assert not module.signature_ok("hmac", "PSP_WEBHOOK_SECRET", good, raw)


def test_route_payload_builds_the_command_data():
    # catches a payload mapping that passes the request body through unmapped
    route = _module(_model()).ROUTES[0]
    assert route["path"] == "hooks/psp/payment-settled" and route["command"] == "settle-payment"
    assert route["payload"]({"paymentId": "com-1", "amount": 49, "extra": 1}) == {"id": "com-1", "amount": 49}


def test_a_value_in_env_is_refused():
    # catches E3: a secret pasted where an env var name belongs
    model = _model()
    model.outbound["postbox"] = {**model.outbound["postbox"], "auth": {"kind": "header", "header": "api-key",
                                                                    "env": "xkeysib-0123456789abcdef0123456789abcdef"}}
    assert any("E3" in e for e in x0010.validate(model))


def test_a_route_to_an_unknown_command_is_refused():
    # catches E4: a route that would dispatch nothing
    model = _model()
    route = model.inbound["psp"]["routes"]["receive-payment-settled"]
    model.inbound["psp"]["routes"]["receive-payment-settled"] = {**route, "command": {**route["command"], "name": "nope"}}
    assert any("E4" in e for e in x0010.validate(model))


def test_an_inbound_file_for_an_outbound_system_is_refused():
    # catches E1: postbox is outbound only
    model = _model()
    model.inbound["postbox"] = {"system": "postbox", "routes": {}}
    assert any("E1" in e for e in x0010.validate(model))


@pytest.mark.parametrize("adapter", [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter])
def test_targets_serve_the_route_and_pass_the_env(adapter):
    # catches a route that is never mounted, or a stack that never hands the secret to the app
    files = adapter().generate(_model()).files()
    assert "hooks.VIEWS.items()" in files["config/urls.py"]
    assert "PSP_WEBHOOK_SECRET: ${PSP_WEBHOOK_SECRET:-}" in files["compose.yaml"]
    assert '"settle-payment": lambda app, data: app.run_settle_payment(' in files["shared/hooks.py"]
    catalog = json.loads(files["dev/catalog.json"])
    postbox = next(s for s in catalog["externalSystems"] if s["name"] == "postbox")
    assert postbox["capabilities"] == [{"name": "send-transactional-template", "wired": "call",
                                      "method": "POST", "path": "/smtp/email"}]


@pytest.mark.parametrize("adapter", [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter])
def test_a_route_onto_a_mutate_answers_the_changed_aggregate_id(adapter):
    # Catches the library's fee-paid route (pay-fine, a mutate) answering `{}`: only a create's
    # returned id reached the answer, while the HTTP mutate route answers `{id}`.
    library = Path(__file__).resolve().parent.parent / "examples" / "library"
    model = create_model(load_directory(library / "model"))
    model.outbound, model.inbound, _ = x0010.load_wiring(library / "external-systems")
    files = adapter().generate(model).files()
    assert "\"identity\": 'id'," in files["shared/external.py"]
    assert 'str(data.get(route["identity"], ""))' in files["shared/hooks.py"]
    assert "else {}" not in files["shared/hooks.py"]


_HOOK_DRIVER = """
import hashlib, hmac, json
from django.test import Client
client = Client()
path = "/hooks/payments/fee-paid"
unsigned = client.post(path, data=b'{"reference": "f1"}', content_type="application/json")
raw = b"not json"
signed = client.post(path, data=raw, content_type="application/json",
                     HTTP_X_SIGNATURE=hmac.new(b"s3", raw, hashlib.sha256).hexdigest())
print("RESULT" + json.dumps({"unsigned": [unsigned.status_code, json.loads(unsigned.content)],
                             "malformed": [signed.status_code, json.loads(signed.content)]}))
"""


@pytest.mark.parametrize("adapter", [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter])
def test_a_refused_webhook_call_names_its_error_code(tmp_path, adapter):
    # catches a webhook 401 or 400 answered without details.errorCode (the 1001 M4 envelope)
    import support

    app = support.write(tmp_path, support.files(adapter, "library"))
    env = {"PAYMENTS_WEBHOOK_SECRET": "s3", "MONGO_URL": "mongodb://127.0.0.1:1", "MONGO_DB": "hooks",
           "ESDB_URL": "http://127.0.0.1:1", "DB_HOST": "127.0.0.1", "DB_PORT": "1"}
    done = support.run_driver(app, _HOOK_DRIVER, env, timeout=60)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-1500:] + done.stderr[-1500:]
    out = json.loads(line[len("RESULT"):])
    assert out["unsigned"] == [401, {"error": "UNAUTHORIZED", "message": "bad or missing token",
                                     "details": {"errorCode": "UNAUTHORIZED"}}]
    assert out["malformed"][0] == 400 and out["malformed"][1]["details"]["errorCode"] == "INVALID_INPUT"


def _always(status: int):
    seen: list[float] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(time_module.monotonic())
            self.send_response(status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


def test_a_provider_that_answers_5xx_counts_and_an_unreachable_one_only_retries(monkeypatch):
    # catches a 5xx or 429 answer read as transient (a provider that always fails retries the
    # handler for ever, never halts), an unreachable provider that counts, or a run of one round
    from esdm2python.runtime import subscriptions as rule

    module = _module(_model())
    handler = module.HANDLERS[0]
    monkeypatch.setenv("POSTBOX_API_KEY", "k")
    for status in (500, 503, 429):
        server, seen = _always(status)
        monkeypatch.setenv("POSTBOX_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        with pytest.raises(module.CallFailed) as failed:
            handler["run"]("listed", {"id": "com-1", "name": "Acme", "email": "a@acme.test"})
        server.shutdown()
        assert not rule.is_transient(failed.value), status
        assert len(seen) >= module.HANDLER_ROUNDS
        assert seen[-1] - seen[0] >= 1.0, "the second round must wait 1 s"
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    monkeypatch.setenv("POSTBOX_BASE_URL", f"http://127.0.0.1:{port}")
    with pytest.raises(module.CallFailed) as failed:
        handler["run"]("listed", {"id": "com-1", "name": "Acme", "email": "a@acme.test"})
    assert rule.is_transient(failed.value)


def test_every_attempt_and_round_is_one_json_log_line(monkeypatch, capsys):
    # catches attempt lines without the receiver's answer or the error, and a plain-text round line
    import json as json_module

    module = _module(_model())
    handler = module.HANDLERS[0]
    monkeypatch.setenv("POSTBOX_API_KEY", "k")
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    server, _ = _always(503)
    monkeypatch.setenv("POSTBOX_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    with pytest.raises(module.CallFailed):
        handler["run"]("listed", {"id": "com-1", "name": "Acme", "email": "a@acme.test"})
    server.shutdown()
    lines = [json_module.loads(line) for line in capsys.readouterr().out.splitlines()]
    calls = [line for line in lines if "externalCall" in line]
    assert calls and all(set(line) == {"externalCall", "attempt", "status", "answer"} and line["status"] == 503
                         for line in calls)
    rounds = [line for line in lines if "handler" in line]
    assert [(line["round"], line["of"]) for line in rounds] == [(1, 2), (2, 2)]
    assert all(set(line) == {"handler", "round", "of", "error"} for line in rounds)
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    monkeypatch.setenv("POSTBOX_BASE_URL", f"http://127.0.0.1:{port}")
    with pytest.raises(module.CallFailed):
        handler["run"]("listed", {"id": "com-1", "name": "Acme", "email": "a@acme.test"})
    lines = [json_module.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(set(line) == {"externalCall", "attempt", "status", "error"} and line["status"] == 0 for line in lines)
