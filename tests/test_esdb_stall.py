"""An EventSourcingDB feed on a stream that stays open and goes silent (a paused container, a
half-open link) ends as an outage within the stall bound: the store sends a heartbeat every
second, so 10 s without a byte is a lost connection. Drives the generated store's observe."""

from __future__ import annotations

import socket
import threading

from support import ADAPTERS, files, run_driver, write

_DRIVER = """
import asyncio, time
from shared import store
from shared import subscriptions as rule
async def go():
    began = time.monotonic()
    try:
        async for _ in store.observe(None):
            pass
        print("RESULT ended", time.monotonic() - began)
    except Exception as error:
        print("RESULT", rule.classify(error), round(time.monotonic() - began, 1), type(error).__name__)
asyncio.run(go())
"""


class GoesSilent:
    """Answers the observe request with its headers and one heartbeat, then sends nothing more."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.held: list[socket.socket] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn = self.sock.accept()[0]
            except OSError:
                return
            self.held.append(conn)
            conn.recv(65536)
            line = b'{"type":"heartbeat"}\n'
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\nTransfer-Encoding: chunked\r\n\r\n"
                         + f"{len(line):x}\r\n".encode() + line + b"\r\n")

    def close(self) -> None:
        for conn in self.held:
            conn.close()
        self.sock.close()


def test_a_feed_on_a_silent_stream_ends_as_an_outage_within_the_stall_bound(tmp_path):
    # catches a feed left `running` for the client's 30 s default (or for ever) while the store
    # keeps the connection and stops sending
    server = GoesSilent()
    try:
        app = write(tmp_path, files(ADAPTERS[1], "library"))
        env = {"ESDB_URL": f"http://127.0.0.1:{server.port}", "ESDB_API_TOKEN": "secret",
               "MONGO_URL": "mongodb://127.0.0.1:1", "MONGO_DB": "stall"}
        done = run_driver(app, _DRIVER, env, timeout=90)
    finally:
        server.close()
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), "")
    parts = line.split()
    assert len(parts) >= 3, done.stdout[-1500:] + done.stderr[-1500:]
    assert parts[1] == "transient", line
    assert 9.0 <= float(parts[2]) < 13.0, line


_LOAD = """
import time
from shared import store
from shared import subscriptions as rule
began = time.monotonic()
try:
    store.load("/loans/1")
    print("RESULT ended", time.monotonic() - began)
except Exception as error:
    print("RESULT", rule.classify(error), round(time.monotonic() - began, 1), type(error).__name__)
"""


def test_a_handler_read_on_a_silent_stream_is_transient_within_the_stall_bound(tmp_path):
    # catches a paged read (a process manager loading its subject) outside the bound or counted
    # as a failed attempt: three paused-store stalls would halt the feed
    server = GoesSilent()
    try:
        app = write(tmp_path, files(ADAPTERS[1], "library"))
        env = {"ESDB_URL": f"http://127.0.0.1:{server.port}", "ESDB_API_TOKEN": "secret",
               "MONGO_URL": "mongodb://127.0.0.1:1", "MONGO_DB": "stall"}
        done = run_driver(app, _LOAD, env, timeout=90)
    finally:
        server.close()
    parts = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), "").split()
    assert len(parts) >= 3, done.stdout[-1500:] + done.stderr[-1500:]
    assert parts[1] == "transient" and 9.0 <= float(parts[2]) < 13.0, parts
