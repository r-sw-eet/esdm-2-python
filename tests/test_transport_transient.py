"""Any transport failure of the event store is an outage (blueprint R6-7): a connection refused,
reset, closed by the peer or broken, or a body that ends early, on any store call and mid-read
of the feed, is TRANSIENT and never counted; a TLS failure and a protocol violation count. The
rule goes by what failed, so a driver's own subclass of OSError is caught by its errno."""

from __future__ import annotations

import asyncio
import errno
import http.client
import json
import ssl

import pytest

from esdm2python.runtime import subscriptions as rule
from support import ADAPTERS, files, needs_esdb, needs_pg, run_driver, store_env, write


class DriverReset(OSError):
    """A new driver's own shape of a reset connection: no ConnectionError, only its errno."""


@pytest.fixture(autouse=True)
def _no_stores(monkeypatch):
    monkeypatch.setattr(rule, "STORES", [])


@pytest.mark.parametrize("error", [
    ConnectionRefusedError(errno.ECONNREFUSED, "refused"),
    ConnectionResetError(errno.ECONNRESET, "reset by peer"),
    BrokenPipeError(errno.EPIPE, "broken pipe"),
    DriverReset(errno.ECONNRESET, "reset by peer"),
    DriverReset(errno.EPIPE, "broken pipe"),
    asyncio.IncompleteReadError(b"{\"type\":", 64),
    http.client.IncompleteRead(b"{\"type\":", 64),
    ssl.SSLEOFError("EOF occurred in violation of protocol"),
], ids=lambda e: type(e).__name__ + str(getattr(e, "errno", "") or ""))
def test_r6_7_a_transport_failure_is_transient(error):
    # catches a rule that lists class names: a driver's own reset or a body that ended early counted
    assert rule.classify(error) == rule.TRANSIENT
    wrapped = RuntimeError("the store call failed")
    wrapped.__cause__ = error
    assert rule.classify(wrapped) == rule.TRANSIENT


@pytest.mark.parametrize("error", [
    ssl.SSLCertVerificationError(1, "certificate verify failed"),
    ssl.SSLError(1, "wrong version number"),
    json.JSONDecodeError("Expecting value", "{\"type\":", 9),
    DriverReset(errno.ENOENT, "no such file"),
], ids=lambda e: type(e).__name__)
def test_r6_7_a_tls_failure_or_a_protocol_violation_counts(error):
    # catches a rule that retries a wrong certificate or an answer it cannot parse for ever
    assert rule.classify(error) == rule.FATAL


def test_r6_6_a_cause_chain_is_read_at_most_32_links_deep():
    # catches a read that walks an unbounded chain: the 40th link decided the kind and the text
    errors = [RuntimeError(f"link {n}") for n in range(39)] + [ConnectionResetError("reset")]
    for outer, inner in zip(errors, errors[1:]):
        outer.__cause__ = inner
    assert rule.classify(errors[0]) == rule.FATAL
    assert rule.describe(errors[0]).count("; caused by ") == rule.CHAIN_LINKS - 1


DRIVER = r'''
import asyncio, errno, json, os, ssl, time
from shared import app as roles, cursor, feed, store, subscriptions as rule
from shared.mongo import get_db
from shared.runtime import get_app
from shared.management.commands import worker

SUBS = {s.id: s for s in worker.SUBSCRIPTIONS}
ESDB = hasattr(store, "_LOCAL")


class DriverReset(OSError):
    pass


def failures():
    if ESDB:
        import aiohttp
        return [aiohttp.ClientOSError(errno.ECONNRESET, "Connection reset by peer"),
                aiohttp.ClientPayloadError("Response payload is not completed"),
                asyncio.IncompleteReadError(b"{\"type\":\"ev", 128)]
    import psycopg
    return [DriverReset(errno.ECONNREFUSED, "Connection refused"),
            psycopg.OperationalError("consuming input failed: server closed the connection unexpectedly"),
            DriverReset(errno.EPIPE, "Broken pipe")]


def tls():
    if ESDB:
        import aiohttp, types
        key = types.SimpleNamespace(host="eventstore", port=3000, ssl=True)
        return aiohttp.ClientConnectorCertificateError(key, ssl.SSLCertVerificationError(1, "certificate verify failed"))
    import psycopg
    return psycopg.OperationalError("SSL error: certificate verify failed")


plan = failures()  # the first on the request, the other two mid-body
real = store.observe


async def flaky(after, types=None):
    if plan:
        error = plan.pop(0)
        if len(plan) < 2:
            yield store.CONNECTED  # the stream opened, then broke
        raise error
    async for item in real(after, types):
        yield item


store.observe = flaky
roles.probe_stores()
cursor.ensure()
cursor.save("titles_1", store.head())
tid = get_app().run_catalog_title("Momo", "A", "isbn", "Roman", 2001, [], "Mitte", 51.9, -12.4, "I", "S")
seen = []


def status():
    return next(s for s in cursor.statuses() if s["id"] == "titles_1")


def done():
    shown = status()
    seen.append((shown["state"], shown.get("attempts", 0)))
    return not plan and get_db()["rm_titles"].find_one({"id": tid}) is not None and shown["state"] == "running"


async def main():
    asyncio.get_running_loop().create_task(feed.run(SUBS["titles_1"]))
    deadline = time.time() + 60
    while time.time() < deadline and not await asyncio.to_thread(done):
        await asyncio.sleep(0.05)

asyncio.new_event_loop().run_until_complete(main())
row = get_db()["subscriptions"].find_one({"_id": "titles_1"}) or {}
print("RESULT " + json.dumps({"done": done(), "left": len(plan), "states": sorted({s for s, _ in seen}),
                              "attempts": sorted({a for _, a in seen}), "failures": row.get("failures") or {},
                              "tls": rule.classify(tls())}), flush=True)
os._exit(0)
'''


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=needs_pg, id="pg"),
                                     pytest.param(ADAPTERS[1], marks=needs_esdb, id="esdb")])
def test_r6_7_a_feed_that_breaks_on_the_request_and_mid_body_retries_and_counts_nothing(tmp_path, adapter):
    # catches a feed failure counted toward a halt (or a TLS failure retried for ever) by the store's own rule
    app = write(tmp_path, files(adapter, "library"))
    done = run_driver(app, DRIVER, store_env(adapter))
    lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, (done.stdout[-3000:], done.stderr[-3000:])
    result = json.loads(lines[-1][len("RESULT "):])
    assert (result["done"], result["left"]) == (True, 0), result
    assert result["attempts"] == [0] and result["failures"] == {}, result
    assert result["tls"] == "fatal"
