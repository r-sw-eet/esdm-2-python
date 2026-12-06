"""GET /health and GET /health/subscriptions answer within their deadline while every store takes
the connection and never answers (a paused container, a half-open link): /health names each store
ERROR after 2 s, /health/subscriptions answers 503 STORE_UNAVAILABLE. Drives the generated app."""

from __future__ import annotations

import json
import socket
import threading

import pytest

from support import ADAPTERS, files, run_driver, write

_DRIVER = """
import json, time
from django.test import Client
client = Client()
out = {}
for path in ("/health", "/health/subscriptions"):
    began = time.monotonic()
    answer = client.get(path)
    out[path] = {"secs": time.monotonic() - began, "code": answer.status_code, "body": json.loads(answer.content)}
print("RESULT" + json.dumps(out))
"""


class SilentStore:
    """Accepts every connection and never sends a byte."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        self.held: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                self.held.append(self.sock.accept()[0])
            except OSError:
                return

    def close(self) -> None:
        for conn in self.held:
            conn.close()
        self.sock.close()


@pytest.fixture
def silent():
    store = SilentStore()
    yield store
    store.close()


@pytest.mark.parametrize("adapter", ADAPTERS, ids=["postgres", "esdb"])
def test_both_health_routes_answer_within_their_deadline_while_every_store_hangs(tmp_path, adapter, silent):
    # catches a health route that waits for the store driver's own timeouts (10 s and more) or
    # answers an empty subscription list with 200 when the read store gave none
    app = write(tmp_path, files(adapter, "library"))
    port = str(silent.port)
    env = {"MONGO_URL": f"mongodb://127.0.0.1:{port}", "MONGO_DB": "silent", "DB_HOST": "127.0.0.1", "DB_PORT": port,
           "DB_NAME": "app", "DB_USER": "app", "DB_PASSWORD": "app", "ESDB_URL": f"http://127.0.0.1:{port}",
           "ESDB_API_TOKEN": "secret", "APP_ROLE": "api"}
    done = run_driver(app, _DRIVER, env, timeout=120)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-2000:] + done.stderr[-2000:]
    out = json.loads(line[len("RESULT"):])
    health, listing = out["/health"], out["/health/subscriptions"]
    assert health["secs"] < 3.0 and listing["secs"] < 3.0, out
    assert health["code"] == 200
    assert health["body"]["status"]["eventStore"] == "ERROR" and health["body"]["status"]["readStore"] == "ERROR"
    assert health["body"]["status"]["subscriptions"] == "ERROR"
    assert listing["code"] == 503 and listing["body"]["details"]["errorCode"] == "STORE_UNAVAILABLE"
