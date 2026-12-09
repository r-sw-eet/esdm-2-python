"""The feed of a generated app over connections that break on purpose."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from family_app import POSTGRES
from live import both, live_app, on_esdb

PLAN = ["drop", "cut", "cut"]
FEED = """
from proxy import Proxy
boot()
requests = []
if pg:
    feed3()
    proxy = Proxy(os.environ["DB_HOST"], int(os.environ["DB_PORT"]), input["tls"])
    proxy.cuts = list(input["plan"])
else:
    stored = [{"specversion": "1.0", "id": str(n), "time": "2026-01-01T00:00:00Z", "source": "https://it", "subject": f"/row/{n}", "type": "test.row.a",
               "datacontenttype": "application/json", "data": {"payload": {}, "nimbusMeta": {"correlationid": "c"}}, "hash": "h", "predecessorhash": "p"}
              for n in (1, 2, 3)]
    def answer(wire):
        if as_store(wire, stored):
            return None
        if wire.path != "/api/v2/data/observe-events":
            return wire.send(200, VERIFIED if wire.path.endswith("verify-token") else END)
        requests.append(1)
        fault = input["plan"][len(requests) - 1] if len(requests) <= len(input["plan"]) else None
        after = int(wire.body["options"].get("lowerBound", {"id": "0"})["id"])
        pending = [{"type": "event", "data": e} for e in stored if int(e["id"]) > after]
        if fault == "drop":  # half a status line, then the connection goes
            wire.conn.sendall(b"HTTP/1.1 2")
            return wire.close()
        if fault == "garbage":
            wire.conn.sendall(b"NOT HTTP AT ALL" + bytes([13, 10, 13, 10]))
            return wire.close()
        if fault == "eof":  # a body without a length that ends in the middle of a line
            wire.conn.sendall(b"HTTP/1.1 200 OK" + bytes([13, 10]) + b"connection: close" + bytes([13, 10, 13, 10])
                              + "".join(json.dumps(p) + chr(10) for p in pending[:1]).encode() + b'{"type":"ev')
            return wire.close()
        wire.open()
        for event in pending[:1] if fault == "cut" else pending:
            wire.line(event)
        if fault == "cut":
            part = b'{"type":"ev'
            wire.conn.sendall(f"{len(part):x}".encode() + bytes([13, 10]) + part + bytes([13, 10]))
            wait(20)
            return wire.close()
        while True:
            wait(500)
            wire.line({"type": "heartbeat", "data": {}})
    server = stand_in(answer, tls=input["tls"])
ensure()
if pg:
    os.environ["DB_HOST"], os.environ["DB_PORT"] = "127.0.0.1", str(proxy.port)
    if input["tls"]:
        os.environ["PGSSLMODE"], os.environ["PGSSLROOTCERT"] = "verify-full", input["ca"]
else:
    os.environ["ESDB_URL"] = server.url
record_pauses()
handled, states, attempts = [], set(), [0]
subscribe(handle=lambda event: handled.append(event.subject))
def over():
    now = status()
    states.add(now["state"])
    attempts[0] = max(attempts[0], now["attempts"])
    return now["state"] == "halted" or (position() == 3 and now["state"] == "running")
until(over, 25_000)
now = status()
return {"handled": sorted(set(handled)), "state": now["state"], "attempts": now["attempts"], "most": attempts[0], "retried": "retrying" in states,
        "cursor": position(), "faults": proxy.hits if pg else min(len(requests), len(input["plan"])), "secured": bool(pg and proxy.secured),
        "error": now.get("error") if now["state"] == "halted" else None}
"""
THROUGH = {"handled": ["/row/1", "/row/2", "/row/3"], "state": "running", "attempts": 0, "most": 0, "retried": True, "cursor": 3, "error": None}


def certificates(folder: Path) -> dict[str, str]:
    """A CA of this test and a certificate for 127.0.0.1 it signed, so no key is kept in the repository."""
    def openssl(*args: str) -> None:
        subprocess.run(["openssl", *args], cwd=folder, check=True, capture_output=True)

    new = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes")
    openssl("req", "-x509", *new, "-days", "1", "-subj", "/CN=test ca", "-keyout", "ca.key", "-out", "ca.pem")
    openssl("req", *new, "-subj", "/CN=127.0.0.1", "-keyout", "key.pem", "-out", "cert.csr")
    (folder / "ext.cnf").write_text("subjectAltName=IP:127.0.0.1,DNS:localhost\nextendedKeyUsage=serverAuth\n")
    openssl("x509", "-req", "-in", "cert.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-days", "1", "-extfile", "ext.cnf", "-out", "cert.pem")
    (folder / "server.pem").write_text((folder / "key.pem").read_text() + (folder / "cert.pem").read_text())
    return {"tls": str(folder / "server.pem"), "ca": str(folder / "ca.pem")}


# blueprint-test: R6-7.feed-transport-failure-is-transient
@both
def test_a_dropped_request_and_a_body_cut_off_twice_are_not_counted(target):
    with live_app(target) as app:
        got = app.ask(FEED, {"plan": PLAN, "tls": None})
    assert got == {**THROUGH, "faults": 3, "secured": False}


# blueprint-test: R6-7.feed-transport-failure-is-transient
@on_esdb
def test_a_body_that_ends_in_a_line_is_not_counted(target):
    with live_app(target) as app:
        got = app.ask(FEED, {"plan": ["eof", "eof"], "tls": None})
    assert got == {**THROUGH, "faults": 2, "secured": False}


# blueprint-test: R6-7.tls-peer-close-is-transient
@both
def test_a_peer_that_closes_under_tls_is_not_counted(target, tmp_path):
    made = certificates(tmp_path)
    with live_app(target) as app:
        got = app.ask(FEED, {"plan": PLAN, **made}, env={"SSL_CERT_FILE": made["ca"]})
    assert got == {**THROUGH, "faults": 3, "secured": target == POSTGRES}


# blueprint-test: R6-7.feed-protocol-violation-counts
@on_esdb
@pytest.mark.parametrize("violation", ["no HTTP", "an untrusted certificate"])
def test_a_violation_of_the_protocol_halts_at_the_third(target, violation, tmp_path):
    given = {"plan": ["garbage"] * 3, "tls": None} if violation == "no HTTP" else {"plan": [], **certificates(tmp_path)}
    with live_app(target) as app:
        got = app.ask(FEED, given)
    assert (got["state"], got["attempts"], got["handled"]) == ("halted", 3, []), got
