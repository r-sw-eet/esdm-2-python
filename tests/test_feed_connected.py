"""A feed counts itself open only once its first read went through (blueprint FeedItem `connected`):
a feed whose every read is refused for a configuration error (a wrong password, a wrong token)
counts each attempt at its cursor and halts `read-after` at 3, instead of flapping back to
`running` and starting its count again on every reconnect."""

from __future__ import annotations

import json

import pytest

import support
from support import ADAPTERS

_DRIVER = """
import asyncio, json
from shared import cursor, feed, keyed
sub = feed.Subscription("titles_1", frozenset({"TitleCataloged"}), lambda e: None, lambda e: "k")
cursor.REGISTRY.register("titles_1")

async def go():
    task = asyncio.create_task(feed.run(sub))
    for _ in range(80):
        await asyncio.sleep(0.25)
        if cursor.REGISTRY.halted("titles_1"):
            break
    task.cancel()

asyncio.run(go())
row = cursor.REGISTRY.statuses_of(["titles_1"])[0]
print("RESULT " + json.dumps({k: row.get(k) for k in ("state", "event", "attempts")}, default=str), flush=True)
"""


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=support.needs_pg, id="postgres"),
                                     pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="esdb")])
def test_a_feed_whose_reads_are_refused_halts_read_after_at_three_attempts(tmp_path, adapter):
    app = support.write(tmp_path, support.files(adapter, "library"))
    env = support.store_env(adapter)
    wrong = {"DB_PASSWORD": "wrong"} if "DB_HOST" in env else {"ESDB_API_TOKEN": "wrong"}
    done = support.run_driver(app, _DRIVER, {**env, **wrong}, timeout=60)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT ")), "")
    assert line, done.stdout[-1500:] + done.stderr[-3000:]
    row = json.loads(line[len("RESULT "):])
    assert row["state"] == "halted" and row["attempts"] == 3, row
    assert row["event"]["type"] == "read-after", row


_RECOVER = """
import asyncio, json, os, pathlib
from shared import cursor, feed, store
if "REAL_PORT" in os.environ:  # the event table exists before the store goes away
    proxied, os.environ["DB_PORT"] = os.environ["DB_PORT"], os.environ["REAL_PORT"]
    store.prepare()
    os.environ["DB_PORT"] = proxied
sub = feed.Subscription("titles_1", frozenset({"TitleCataloged"}), lambda e: None, lambda e: "k")
cursor.REGISTRY.register("titles_1")
seen = []

async def go():
    task = asyncio.create_task(feed.run(sub))
    for _ in range(120):
        await asyncio.sleep(0.25)
        row = cursor.REGISTRY.statuses_of(["titles_1"])[0]
        seen.append(row["state"])
        if row["state"] == "retrying" and not pathlib.Path(os.environ["OPEN"]).exists():
            pathlib.Path(os.environ["OPEN"]).touch()
        if pathlib.Path(os.environ["OPEN"]).exists() and row["state"] == "running" and "retrying" in seen:
            break
    task.cancel()

asyncio.run(go())
row = cursor.REGISTRY.statuses_of(["titles_1"])[0]
print("RESULT " + json.dumps({"seen": sorted(set(seen)), "last": seen[-1], "error": row.get("error")}), flush=True)
"""


class ClosedUntil:
    """Closes every connection at once until the flag file exists, then forwards to the store."""

    def __init__(self, target: tuple[str, int], flag) -> None:
        import socket
        import threading

        self.target, self.flag = target, flag
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        import socket
        import threading

        while True:
            try:
                client = self.sock.accept()[0]
            except OSError:
                return
            if not self.flag.exists():
                client.close()
                continue
            upstream = socket.create_connection(self.target)
            for a, b in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pipe, args=(a, b), daemon=True).start()

    @staticmethod
    def _pipe(source, sink) -> None:
        try:
            while chunk := source.recv(65536):
                sink.sendall(chunk)
        except OSError:
            pass
        finally:
            sink.close()

    def close(self) -> None:
        self.sock.close()


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=support.needs_pg, id="postgres"),
                                     pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="esdb")])
def test_a_fresh_feed_runs_again_once_the_store_is_back(tmp_path, adapter):
    # catches a feed without a cursor yet whose recovered read never clears its `retrying read-after`
    app = support.write(tmp_path, support.files(adapter, "library"))
    env = support.store_env(adapter)
    flag = tmp_path / "open"
    if "DB_HOST" in env:
        proxy = ClosedUntil((env["DB_HOST"], int(env["DB_PORT"])), flag)
        env["REAL_PORT"], env["DB_PORT"] = env["DB_PORT"], str(proxy.port)
    else:
        host, port = env["ESDB_URL"].rsplit("/", 1)[-1].split(":")
        proxy = ClosedUntil((host, int(port)), flag)
        env["ESDB_URL"] = f"http://127.0.0.1:{proxy.port}"
    try:
        done = support.run_driver(app, _RECOVER, {**env, "OPEN": str(flag)}, timeout=90)
    finally:
        proxy.close()
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT ")), "")
    assert line, done.stdout[-1500:] + done.stderr[-3000:]
    row = json.loads(line[len("RESULT "):])
    assert "retrying" in row["seen"] and row["last"] == "running", row
