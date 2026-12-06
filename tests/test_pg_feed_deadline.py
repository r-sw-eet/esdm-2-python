"""A PostgreSQL feed page read has a deadline: when the store keeps the connection and stops
answering (a paused container, a half-open link) the read fails as an outage after 10 s, so the
feed shows `retrying` instead of `running` for the whole outage. A proxy in front of the real
store goes silent once the feed has read its first page."""

from __future__ import annotations

import socket
import threading
from pathlib import Path

import support
from esdm2python.adapters.django import DjangoEventSourcingAdapter

pytestmark = support.needs_pg

_DRIVER = """
import asyncio, os, pathlib, time
from shared import store
from shared import subscriptions as rule
store.prepare()
async def go():
    feed = store.observe(None)
    await feed.__anext__()
    pathlib.Path(os.environ["SILENCE"]).touch()
    began = time.monotonic()
    try:
        while True:
            await feed.__anext__()
    except Exception as error:
        print("RESULT", rule.classify(error), round(time.monotonic() - began, 1), type(error).__name__, flush=True)
    os._exit(0)  # the hung read's thread would hold the loop's shutdown
asyncio.run(go())
"""


class GoesSilent:
    """Forwards to the store until the flag file exists, then passes nothing on."""

    def __init__(self, target: tuple[str, int], flag: Path) -> None:
        self.target, self.flag = target, flag
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(32)
        self.port = self.sock.getsockname()[1]
        self.open: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client = self.sock.accept()[0]
            except OSError:
                return
            upstream = socket.create_connection(self.target)
            self.open += [client, upstream]
            threading.Thread(target=self._pipe, args=(client, upstream), daemon=True).start()
            threading.Thread(target=self._pipe, args=(upstream, client), daemon=True).start()

    def _pipe(self, source: socket.socket, sink: socket.socket) -> None:
        try:
            while chunk := source.recv(65536):
                if not self.flag.exists():
                    sink.sendall(chunk)
        except OSError:
            pass

    def close(self) -> None:
        for conn in self.open:
            conn.close()
        self.sock.close()


def test_a_feed_page_read_on_a_silent_store_ends_as_an_outage_within_the_deadline(tmp_path):
    # catches a feed read that waits for ever on a connection the store keeps and never answers
    env = support.store_env(DjangoEventSourcingAdapter)
    flag = tmp_path / "silence"
    proxy = GoesSilent((env["DB_HOST"], int(env["DB_PORT"])), flag)
    try:
        app = support.write(tmp_path, support.files(DjangoEventSourcingAdapter, "library"))
        done = support.run_driver(app, _DRIVER, {**env, "DB_PORT": str(proxy.port), "SILENCE": str(flag)},
                                  timeout=60)
    finally:
        proxy.close()
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), "")
    parts = line.split()
    assert len(parts) >= 3, done.stdout[-1500:] + done.stderr[-1500:]
    assert parts[1] == "transient", line
    assert float(parts[2]) < 14.0, line
