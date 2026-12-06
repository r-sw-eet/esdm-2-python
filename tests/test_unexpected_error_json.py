"""An error no route answers is still a JSON answer in the 0004 envelope (1001 M4), never the web
framework's HTML 500 page: status 500, `{error, message, details: {errorCode}}`, on a command and on
a query, with the debug page on or off. Breaking input: an app method or finder that raises."""

from __future__ import annotations

import json

import pytest

from support import ADAPTERS, files, run_driver, write

_DRIVER = """
import json
from django.test import Client
from tasks import finders, views


class Broken:
    def __getattr__(self, name):
        def boom(*args, **kwargs):
            raise RuntimeError("boom")
        return boom


def broken_finder(query):
    raise KeyError("boom")


views.get_app = lambda: Broken()
views.finders.list_tasks = broken_finder
client = Client(HTTP_HOST="localhost", raise_request_exception=False)
out = {}
for name, answer in (("command", client.post("/tasks/add-task", data=json.dumps({"title": "x"}),
                                              content_type="application/json")),
                     ("query", client.get("/tasks/list-tasks"))):
    out[name] = {"code": answer.status_code, "type": answer.get("Content-Type"), "body": answer.content.decode()[:300]}
print("RESULT" + json.dumps(out))
"""


@pytest.mark.parametrize("debug", ["1", "0"])
@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_unanswered_error_is_a_json_500(tmp_path, adapter, debug):
    app = write(tmp_path, files(adapter, "todo"))
    done = run_driver(app, _DRIVER, {"APP_ROLE": "api", "APP_DEBUG": debug}, timeout=60)
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(next(line for line in done.stdout.splitlines() if line.startswith("RESULT"))[6:])
    for name, answer in out.items():
        assert answer["code"] == 500, (name, answer)
        assert answer["type"] == "application/json", (name, answer)
        body = json.loads(answer["body"])
        assert body == {"error": "INTERNAL_SERVER_ERROR", "message": "Internal server error",
                        "details": {"errorCode": "INTERNAL_SERVER_ERROR"}}, (name, body)


_TRANSIENT = """
import json
from django.test import Client
from pymongo.errors import NetworkTimeout
from tasks import views


def stalled(query):
    raise NetworkTimeout("read store timed out")


views.finders.list_tasks = stalled
client = Client(HTTP_HOST="localhost", raise_request_exception=False)
answer = client.get("/tasks/list-tasks")
print("RESULT" + json.dumps({"code": answer.status_code, "type": answer.get("Content-Type"),
                             "body": answer.content.decode()[:400]}))
"""


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_unanswered_transient_error_is_a_503_store_unavailable(tmp_path, adapter):
    # catches a store that gave no answer in time answered as a bare 500 (1002 section 10): a client
    # and a load balancer then take a passing outage for a broken app
    app = write(tmp_path, files(adapter, "todo"))
    done = run_driver(app, _TRANSIENT, {"APP_ROLE": "api", "APP_DEBUG": "0"}, timeout=60)
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(next(line for line in done.stdout.splitlines() if line.startswith("RESULT"))[6:])
    assert out["code"] == 503 and out["type"] == "application/json", out
    body = json.loads(out["body"])
    assert body["error"] == "SERVICE_UNAVAILABLE" and body["details"] == {"errorCode": "STORE_UNAVAILABLE"}
    assert body["message"] == "a store gave no answer in time: NetworkTimeout: read store timed out"
