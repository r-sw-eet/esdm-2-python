"""The processes of a generated app: boot, probes, heartbeat, health and the maintenance command."""

from __future__ import annotations

import datetime as dt
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
import pytest
import stores
import yaml
from family_app import BOTH, family_app
from live import both, free_port, live_app, on_postgres, opened
from pymongo import MongoClient

DIRECTORY, SEARCH = "0008-query-parameters", "0009-search-index"


def until(ask, seconds: float = 20) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if ask():
            return True
        time.sleep(0.02)
    return False


# blueprint-test: S3-app.dead-feed-ends-the-worker
@both
@pytest.mark.parametrize("ending", ["raise RuntimeError('dead')", "return"])
def test_a_feed_that_ends_ends_the_worker(target, ending):
    def dead(files: dict[str, str]) -> None:
        files["shared/feed.py"] += f"""

_follow = run


async def run(subscription):
    if subscription.id == "companies_1":
        return await _follow(subscription)
    await asyncio.sleep(1)
    import os
    print("beat before the end:", os.path.exists(os.environ["OPS_HEARTBEAT"]), flush=True)
    {ending}
"""

    with live_app(target, SEARCH, change=dead) as app:
        worker = app.manage("worker", APP_ROLE="worker", WORKER_PROCESSES="1")
        code = worker.exit(30)
        assert "beat before the end: True" in worker.output()
        assert "The feed of companies_tuned_1 ended" in worker.output()
        assert (code, os.path.exists(app.env["OPS_HEARTBEAT"])) == (1, False)


# blueprint-test: R7-10.command-before-start-positions-is-refused
@both
def test_a_command_before_the_subscriptions_have_their_start_is_refused_and_stores_nothing(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
charge = lambda: post("/fines/charge-fine", {"id": "f1", "loanId": "l1", "readerId": "r1", "amount": 200})
early, stored = charge(), len(events())
started()
return {"early": [early.status, early.body["details"]["errorCode"], early.headers.get("retry-after")], "stored": stored,
        "after": charge().status < 300, "events": len(events())}
""")
    assert got == {"early": [503, "STARTING", "1"], "stored": 0, "after": True, "events": 1}


# blueprint-test: R7-10.old-heartbeat-is-removed-before-the-probe
@both
def test_the_beat_of_an_earlier_worker_is_gone_before_the_stores_answer(target):
    with live_app(target, DIRECTORY, events=False) as app, socket.create_server(("127.0.0.1", 0)) as silent:
        held = []
        threading.Thread(target=lambda: held.append(silent.accept()), daemon=True).start()
        beat = Path(app.env["OPS_HEARTBEAT"])
        beat.write_text((dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)).isoformat())
        alive = [app.ops("status", "--alive")["code"]]
        port = str(silent.getsockname()[1])
        worker = app.manage("worker", APP_ROLE="worker", ESDB_URL=f"http://127.0.0.1:{port}", DB_HOST="127.0.0.1", DB_PORT=port)
        assert until(lambda: held), worker.output()
        # the probe is open now and has no answer yet
        gone = not beat.exists()
        alive.append(app.ops("status", "--alive")["code"])
        assert (alive, gone, "waiting for" in worker.output()) == ([0, 1], True, False)


# blueprint-test: P1002-13.alive-reads-the-heartbeat
@both
def test_alive_goes_by_the_age_of_the_heartbeat_only(target):
    with live_app(target, SEARCH, events=False) as app:
        beat = Path(app.env["OPS_HEARTBEAT"])
        codes = []

        def beaten(seconds: float) -> None:
            at = time.time() - seconds
            beat.write_text(dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat() + "\n")

        def alive() -> None:
            codes.append(app.ops("status", "--alive")["code"])

        beaten(1)
        alive()
        app.ask("""
ensure("companies_1")
coll("subscriptions").update_one({"_id": "companies_1"}, {"$set": {"state": "halted", "event_id": "1", "event_type": "t", "error": "x", "attempts": 3}})
""")
        alive()
        status = app.ops("status")["code"]
        beaten(31)
        alive()
        beat.unlink()
        alive()
    assert (codes, status) == ([0, 0, 1, 1], 1)


# blueprint-test: S4.api-healthcheck-needs-200
@pytest.mark.parametrize("target", BOTH)
def test_the_healthcheck_of_the_api_passes_on_200_only(target):
    service = yaml.safe_load(family_app(DIRECTORY, target)["compose.yaml"])["services"]["api"]
    kind, program, *args = service["healthcheck"]["test"]
    assert (kind, program) == ("CMD", "python")
    port = free_port()
    args = [arg.replace(":8000/", f":{port}/") for arg in args]
    assert f":{port}/health" in " ".join(args)

    def check() -> int:
        return subprocess.run([sys.executable, *args], capture_output=True).returncode

    codes = []
    for status in (200, 503):
        class Answers(BaseHTTPRequestHandler):
            def do_GET(self, status=status):
                self.send_response(status)
                self.end_headers()

            def log_message(self, *_):
                pass

        with HTTPServer(("127.0.0.1", port), Answers) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            codes.append(check())
            server.shutdown()
    codes.append(check())
    assert codes[0] == 0 and codes[1] != 0 and codes[2] != 0, codes


# blueprint-test: P1002-3.unreadable-status-is-error
@both
def test_a_status_that_cannot_be_read_is_shown_as_error(target):
    with live_app(target, SEARCH) as app:
        got = app.ask("""
from pymongo.errors import OperationFailure
boot()
started()
before = get("/health").body["status"]
def refuse(call):
    if call.collection == "subscriptions" or call.collection.startswith("pm_"):
        raise OperationFailure("not authorized", 13)
on_mongo(refuse)
answer = get("/health")
after = answer.body["status"]
return {"before": [before["subscriptions"], before["processes"]], "status": answer.status, "after": [after["subscriptions"], after["processes"]]}
""")
    assert got == {"before": ["OK", "OK"], "status": 200, "after": ["ERROR", "ERROR"]}


QUIET = """
import json, os, socket, sys
tried = []
connect = socket.socket.connect
def seen(self, address):
    tried.append(address[1] if isinstance(address, tuple) else None)
    return connect(self, address)
socket.socket.connect = seen
import django
django.setup()
from django.test import Client
from opentelemetry import metrics, trace
from shared import app, otel, readiness
otel.register()
app.probe_stores()
readiness.ensure_indexes()
readiness.upgrade_rows()
answer = Client().get("/listing/find-companies")
span = trace.get_tracer("x").start_span("x")
print(json.dumps({"status": answer.status_code, "recording": span.is_recording(), "sdk": "opentelemetry.sdk" in sys.modules,
                  "otlp": [p for p in tried if p in (4317, 4318)], "tried": len(tried) > 0}))
"""


# blueprint-test: R3-5.no-endpoint-no-telemetry
@both
def test_without_an_endpoint_nothing_is_exported(target):
    with live_app(target, DIRECTORY, events=False) as app:
        (app.folder / "quiet.py").write_text(QUIET)
        run = app.run(sys.executable, "quiet.py", OTEL_EXPORTER_OTLP_ENDPOINT="")
        assert run.exit() == 0, run.output()
        got = json.loads(run.output().splitlines()[-1])
    assert got == {"status": 200, "recording": False, "sdk": False, "otlp": [], "tried": True}


# blueprint-test: S3-app.read-store-probe-needs-the-login
@both
def test_the_probe_of_the_read_store_needs_a_login_with_rights(target):
    admin = stores.needed("ESDM2PYTHON_TEST_MONGO_AUTH")
    user = "u" + uuid.uuid4().hex[:8]
    url = urlsplit(admin)

    def at(login: str) -> str:
        return url._replace(netloc=f"{login}@{url.hostname}:{url.port}" if login else f"{url.hostname}:{url.port}").geturl()

    with MongoClient(admin) as client, live_app(target, DIRECTORY, events=False) as app:
        client["admin"].command("createUser", user, pwd="pw", roles=[{"role": "read", "db": "elsewhere"}])
        try:
            seen = [app.ask("""
from shared.mongo import probe
error = thrown(probe)
return "passes" if error is None else "misconfigured" if rule.configuration(error) else f"{rule.classify(error)} {error}"
""", env={"MONGO_URL": one, "MONGO_DB": "app"}) for one in (admin, at(""), at("root:wrong"), at(f"{user}:pw"))]
        finally:
            client["admin"].command("dropUser", user)
    assert seen == ["passes", "misconfigured", "misconfigured", "misconfigured"]


# blueprint-test: R4-1.insufficient-privilege-at-boot-exits-78
@on_postgres
def test_a_role_without_any_grant_on_the_store_ends_the_boot_with_78(target):
    with live_app(target, DIRECTORY) as app:
        app.ask("boot()")
        role = "bare_" + uuid.uuid4().hex[:8]
        with psycopg.connect(host=app.env["DB_HOST"], port=app.env["DB_PORT"], dbname=app.env["DB_NAME"], user=app.env["DB_USER"],
                             password=app.env["DB_PASSWORD"], autocommit=True) as sql:
            sql.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'pw'")
            try:
                worker = app.manage("worker", APP_ROLE="worker", DB_USER=role, DB_PASSWORD="pw")
                assert worker.exit(30) == 78, worker.output()
                assert "configuration error: eventStore" in worker.output()
                assert "42501" in worker.output()
            finally:
                worker.stop()
                sql.execute(f"DROP ROLE {role}")


@both
def test_idle_kept_alive_connections_leave_the_api_open(target):
    """With more idle connections than threads every further one waited for seconds, its health check included."""
    with live_app(target, DIRECTORY) as app:
        app.ask("boot()\nstarted()")
        port = free_port()
        server = opened(app, port, APP_ROLE="api", WEB_CONCURRENCY="1")

        def asked(sock: socket.socket) -> bytes:
            sock.sendall(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            return sock.recv(65536)

        def up() -> bool:
            try:
                with socket.create_connection(("127.0.0.1", port), 5) as sock:
                    return asked(sock).startswith(b"HTTP/1.1 200")
            except OSError:
                return False

        assert until(up), server.output()
        idle = []
        start = time.monotonic()
        try:
            for _ in range(40):
                idle.append(socket.create_connection(("127.0.0.1", port), 5))
                assert asked(idle[-1]).startswith(b"HTTP/1.1 200"), f"after {len(idle)} connections"
            assert time.monotonic() - start < 20
        finally:
            for sock in idle:
                sock.close()


# a connection lost inside the driver, where no query waits for it, must not end the process
@on_postgres
def test_a_lost_postgresql_connection_never_ends_the_worker(target):
    from proxy import Proxy

    with live_app(target) as app:
        proxy = Proxy(app.env["DB_HOST"], int(app.env["DB_PORT"]))
        app.ask("boot()")
        worker = app.manage("worker", APP_ROLE="worker", DB_HOST="127.0.0.1", DB_PORT=str(proxy.port))
        assert until(lambda: os.path.exists(app.env["OPS_HEARTBEAT"])), worker.output()
        written = []
        writing = threading.Thread(target=lambda: written.append(app.ask("""
boot()
for n in range(60):
    append("library.fine.fine-charged", f"/fine/f{n}", {"id": f"f{n}", "loanId": "l", "readerId": f"r{n}", "amount": 1, "status": "open"})
    wait(150)
return len(events("library.fine.fine-charged"))
""")))
        writing.start()
        for i in range(28):
            proxy.cut()
            time.sleep(0.037 * (i % 5) + 0.15)
        writing.join()
        got = app.ask("""
rows = coll("rm_fines")
until(lambda: rows.count_documents({}) == 60, 40_000)
return rows.count_documents({})
""")
        assert (written, got, worker.child.poll()) == ([60], 60, None), worker.output()
