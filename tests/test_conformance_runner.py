"""The conformance runner itself; its pure steps are in the vectors `runner-*`."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import conformance_c4
import pytest
import yaml
from family_app import BOTH, family_app, write_files

WIRING = {"wiring": "esdm-2-python/tests/family/examples/0010-external-systems/external-systems"}


# blueprint-test: C4-3.override-publishes-only-the-api
@pytest.mark.parametrize("target", BOTH)
def test_only_the_api_has_a_port_and_both_roles_call_the_mock(target, tmp_path):
    folder = write_files(tmp_path, family_app("0010-external-systems", target))
    emitted = conformance_c4.merged_compose(folder, "c4-test")
    assert all("ports" in emitted["services"][name] for name in ("eventstore", "readstore", "api"))
    services = conformance_c4.run_compose(emitted, 18130, 18134, WIRING, Path("/c4mock.py"))["services"]
    mock = services.pop("mock")
    published = {name: service["ports"] for name, service in services.items() if "ports" in service}
    assert published == {"api": ["127.0.0.1:18130:8000"]}
    assert mock["ports"] == ["127.0.0.1:18134:9000"]
    for role in ("api", "worker"):
        wanted = {"POSTBOX_BASE_URL": "http://mock:9000/postbox", "PSP_BASE_URL": "http://mock:9000/psp",
                  "PSP_WEBHOOK_SECRET": conformance_c4.WEBHOOK_SECRET, "APP_ROLE": role,
                  "POSTBOX_API_KEY": conformance_c4.OUTBOUND_KEY, "PSP_API_KEY": conformance_c4.OUTBOUND_KEY}
        environment = services[role]["environment"]
        assert {name: environment.get(name) for name in wanted} == wanted


# blueprint-test: C4-5.checkpoint-waits-until-it-settles
def test_a_checkpoint_waits_for_the_row_of_the_step_before_it():
    start = time.monotonic()

    class App(BaseHTTPRequestHandler):
        def do_GET(self):
            rows = [] if time.monotonic() - start < 2 else [{"id": "a"}]
            body = json.dumps({"items": rows, "total": len(rows)}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), App)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        told = conformance_c4.converge(server.server_port, [{"name": "tasks", "get": "tasks/list-tasks"}], {})
    finally:
        server.shutdown()
        server.server_close()
    assert [(one["status"], one["body"]) for one in told] == [(200, {"items": [{"id": "a"}], "total": 1})]


# blueprint-test: C4.mock-fails-the-first-call
def test_the_mock_fails_the_first_call_of_a_capability_and_knows_its_routes(tmp_path):
    (tmp_path / "mock.py").write_text(conformance_c4.MOCK_SOURCE)
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    routes = {"postbox": conformance_c4.outbound_routes(WIRING)["postbox"]}

    def ask(method: str, path: str):
        request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, data=b"{}" if method == "POST" else None)
        try:
            with urllib.request.urlopen(request, timeout=5) as answer:
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as refused:
            return refused.code, json.loads(refused.read())

    with subprocess.Popen([sys.executable, tmp_path / "mock.py", json.dumps(routes), str(port)]) as mock:
        try:
            for _ in range(200):
                try:
                    assert ask("GET", "/mock/postbox/calls") == (200, {"capability": None, "attempts": 0})
                    break
                except urllib.error.URLError:
                    time.sleep(0.05)
            calls = ["/postbox/smtp/email", "/postbox/smtp/email", "/postbox/unknown"]
            assert [ask("POST", path)[0] for path in calls] == [500, 200, 404]
            assert ask("GET", "/mock/postbox/calls") == (200, {"capability": "send-transactional-template", "attempts": 2})
        finally:
            mock.kill()


# blueprint-test: C4-7.missing-golden-file-fails
def test_a_scenario_without_a_golden_file_fails_the_run(tmp_path):
    (tmp_path / "scenarios").mkdir()
    (tmp_path / "registry.yaml").write_text("divergences: []\n")
    # no target of its own: nothing is booted, so only the golden file decides
    (tmp_path / "scenarios/none.yaml").write_text(yaml.safe_dump(
        {"app": "none", "model": "esdm-2-python/tests/family/examples/library/model", "targets": [], "steps": [],
         "checkpoints": []}))

    def run():
        return subprocess.run([sys.executable, conformance_c4.__file__, "none"], env={**os.environ, "C4_DIR": str(tmp_path)},
                              capture_output=True, text=True, check=False)

    missing = run()
    assert (missing.returncode, "no golden file" in missing.stdout) == (1, True), missing
    (tmp_path / "golden").mkdir()
    (tmp_path / "golden/none.observations.json").write_text('{"steps": [], "checkpoints": []}')
    assert run().returncode == 0


STEPS = [
    {"name": "submit", "post": "intake/submit", "body": {}},
    {"name": "quote-drafted", "get": "quoting/list", "poll": True, "min_rows": 2, "poll_timeout": 5},
]


@pytest.fixture
def clock(monkeypatch):
    now = {"at": 0.0}
    monkeypatch.setattr(conformance_c4.time, "time", lambda: now["at"])
    monkeypatch.setattr(conformance_c4.time, "sleep", lambda seconds: now.__setitem__("at", now["at"] + seconds))


@pytest.mark.parametrize(("rows", "stalled"), [(1, ["quote-drafted"]), (2, [])])
def test_a_poll_whose_rows_never_come_is_reported(clock, monkeypatch, rows, stalled):
    items = [{"id": "q1"}, {"id": "q2"}][:rows]
    monkeypatch.setattr(conformance_c4, "http", lambda port, method, *_: (200, {"items": items} if method == "GET" else {"id": "x"}))
    assert conformance_c4.run_steps(1, STEPS)[2] == stalled


@pytest.mark.parametrize(("last", "stalled"), [(2, []), (1, ["changed"])])
def test_a_poll_waits_for_a_row_with_the_wanted_values(clock, monkeypatch, last, stalled):
    reads = iter([1, 1, *[last] * 100])
    monkeypatch.setattr(conformance_c4, "http", lambda *_: (200, {"items": [{"id": "c1", "room": "A"}, {"id": "c2", "minimum": next(reads), "room": "B"}]}))
    step = {"name": "changed", "get": "enrolment/list", "poll": True, "row_has": {"minimum": 2, "room": "B"}}
    out, _, missed = conformance_c4.run_steps(1, [step])
    assert (out[0]["body"]["items"][1]["minimum"], missed) == (last, stalled)


def test_checkpoints_that_never_settle_are_reported(clock, monkeypatch):
    totals = iter(range(1000))
    monkeypatch.setattr(conformance_c4, "http", lambda *_: (200, {"items": [], "total": next(totals)}))
    assert conformance_c4.converge(1, [{"name": "list", "get": "quoting/list"}], {}) is None


@pytest.mark.parametrize("golden, got", [("10", "10.0"), ("0", "-0.0"), ("10", '"10"'), ("1", "true")])
def test_an_answer_with_another_json_text_is_a_divergence(golden, got):
    def seen(text: str) -> list[dict]:
        return [{"kind": "checkpoint", "key": "GET x#y", "status": 200, "body": json.loads(f'{{"amount": {text}}}')}]

    found = conformance_c4.compare(seen(golden), seen(got), [], "python-postgres")
    assert found == {"passed": False, "divergences": [
        {"record": "GET x#y", "field": "body.amount", "golden": golden, "got": got, "masked": False}]}
