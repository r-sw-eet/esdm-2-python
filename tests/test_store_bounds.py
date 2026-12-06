"""A command on a store that keeps its connection and stops answering fails as unavailable within
the store's bound (blueprint: WRITE_DEADLINE_MS 20 s on an append, READ_DEADLINE_MS 10 s on a read): 503
SERVICE_UNAVAILABLE with errorCode STORE_UNAVAILABLE, never a bare 500 and never a hang. The PG
classifier treats 53300 (too many connections) as transient and 08P01 (protocol violation) not."""

from __future__ import annotations

import json

import support
from esdm2python.adapters.django import DjangoEventSourcingAdapter
from test_pg_feed_deadline import GoesSilent

pytestmark = support.needs_pg

_DRIVER = """
import json, os, pathlib, time
from django.core.management import call_command
call_command("boot")
from django.test import Client
client = Client(HTTP_HOST="localhost")
assert client.post("/fines/charge-fine", {"readerId": "R0", "loanId": "L0", "amount": 1},
                   content_type="application/json").status_code == 200
pathlib.Path(os.environ["SILENCE"]).touch()
answers = {}
for path, body in (("/fines/charge-fine", {"readerId": "R1", "loanId": "L1", "amount": 1}),
                   ("/members/register-reader", {"name": "Ann", "email": "ann@example.org"})):
    began = time.monotonic()
    response = client.post(path, body, content_type="application/json")
    answers[path] = [response.status_code, round(time.monotonic() - began, 1), response.content.decode()]
print("RESULT " + json.dumps(answers), flush=True)
os._exit(0)
"""


def test_a_command_on_a_silent_store_answers_503_within_the_bound(tmp_path):
    env = support.store_env(DjangoEventSourcingAdapter)
    flag = tmp_path / "silence"
    proxy = GoesSilent((env["DB_HOST"], int(env["DB_PORT"])), flag)
    try:
        app = support.write(tmp_path, support.files(DjangoEventSourcingAdapter, "library"))
        done = support.run_driver(app, _DRIVER, {**env, "APP_ROLE": "api", "DB_PORT": str(proxy.port),
                                                 "SILENCE": str(flag)}, timeout=120)
    finally:
        proxy.close()
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT ")), "")
    assert line, done.stdout[-1500:] + done.stderr[-3000:]
    for path, (status, seconds, body) in json.loads(line[len("RESULT "):]).items():
        assert status == 503, (path, status, body)
        assert json.loads(body)["details"]["errorCode"] == "STORE_UNAVAILABLE", (path, body)
        assert seconds < 25.0, (path, seconds)


def test_the_pg_classifier_reads_53300_as_transient_and_08p01_as_fatal(tmp_path):
    app = support.write(tmp_path, support.files(DjangoEventSourcingAdapter, "library"))
    done = support.run_driver(app, """
import psycopg
from shared import store
print("RESULT", store.classify(psycopg.errors.lookup("53300")("too many")),
      store.classify(psycopg.errors.lookup("08P01")("protocol")), store.classify(psycopg.errors.lookup("08006")("gone")))
""", support.store_env(DjangoEventSourcingAdapter), timeout=60)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), "")
    assert line.split()[1:] == ["transient", "fatal", "transient"], done.stdout + done.stderr[-2000:]


_ESDB_DRIVER = """
import json, time
from shared import store
from shared import subscriptions as rule
answers = {}
for name, call in (("head", store.head), ("load", lambda: store.load("/fines/F1")), ("recent", lambda: store.recent(5))):
    began = time.monotonic()
    try:
        call()
        answers[name] = ["answered", 0]
    except Exception as error:
        answers[name] = [rule.classify(error), round(time.monotonic() - began, 1)]
print("RESULT " + json.dumps(answers), flush=True)
"""


@support.needs_esdb
def test_every_esdb_call_on_a_silent_server_fails_unreachable_within_the_stall_bound(tmp_path):
    # a listener that accepts the connection and never sends a byte, not even headers
    import socket

    from esdm2python.adapters.django import DjangoEventSourcingDbAdapter

    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(64)
    try:
        app = support.write(tmp_path, support.files(DjangoEventSourcingDbAdapter, "library"))
        env = {**support.store_env(DjangoEventSourcingDbAdapter), "ESDB_URL": f"http://127.0.0.1:{silent.getsockname()[1]}"}
        done = support.run_driver(app, _ESDB_DRIVER, env, timeout=150)
    finally:
        silent.close()
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT ")), "")
    assert line, done.stdout[-1500:] + done.stderr[-3000:]
    for name, (kind, seconds) in json.loads(line[len("RESULT "):]).items():
        assert kind == "transient" and seconds < 14.0, (name, kind, seconds)
