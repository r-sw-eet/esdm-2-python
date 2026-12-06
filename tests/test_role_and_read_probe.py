"""Boot rules of 1001 M16 on the generated app: an unset or unknown APP_ROLE ends the process
with 64 (never runs as `all`), and the read store probe is a real authenticated call on the
app's database (`listCollections`), which a MongoDB with access control refuses without the
login, while a `ping` would pass. The probe test needs ESDM2PYTHON_TEST_MONGO_AUTH, a MongoDB URL
with credentials of a server that runs with access control."""

from __future__ import annotations

import os
import subprocess
from urllib.parse import urlsplit, urlunsplit

import pytest

from support import ADAPTERS, files, run_driver, write

MONGO_AUTH = os.environ.get("ESDM2PYTHON_TEST_MONGO_AUTH", "")


@pytest.mark.parametrize("role", [None, "", "everything"], ids=["unset", "empty", "unknown"])
@pytest.mark.parametrize("adapter", ADAPTERS, ids=["python", "python-esdb"])
def test_an_unset_or_unknown_role_ends_the_process_with_64(tmp_path, adapter, role):
    # catches a role reader that falls back to `all` (api and worker in one container)
    app = write(tmp_path, files(adapter, "library"))
    env = {k: v for k, v in os.environ.items() if k != "APP_ROLE"}
    if role is not None:
        env["APP_ROLE"] = role
    source = "os.environ.pop('APP_ROLE', None)\n" if role is None else f"os.environ['APP_ROLE'] = {role!r}\n"
    done = run_driver(app, source + "from shared import app\napp.main()\nprint('ran')", {}, timeout=60)
    assert done.returncode == 64 and "ran" not in done.stdout, done.stderr[-800:]
    start = subprocess.run(["sh", str(app / "start.sh")], env=env, capture_output=True, text=True, timeout=30)
    assert start.returncode == 64


_PROBE = """
import json
from shared import subscriptions as rule
from shared.mongo import get_db, probe
try:
    probe()
    out = "OK"
except Exception as error:
    out = "MISCONFIGURED" if rule.configuration(error) else "ERROR " + rule.describe(error)
ping = get_db().client.admin.command("ping").get("ok")
print("RESULT" + json.dumps({"probe": out, "ping": ping}))
"""


@pytest.mark.skipif(not MONGO_AUTH, reason="ESDM2PYTHON_TEST_MONGO_AUTH not set")
@pytest.mark.parametrize("login", ["right", "none", "wrong"])
def test_the_read_store_probe_needs_the_login_where_a_ping_would_not(tmp_path, login):
    # catches a read store probe that is a `ping`: it answers without credentials, so a missing
    # or wrong login boots the app instead of ending it with 78
    import json

    app = write(tmp_path, files(ADAPTERS[1], "library"))
    parts = urlsplit(MONGO_AUTH)
    host = parts.netloc.rsplit("@", 1)[-1]
    netloc = {"right": parts.netloc, "none": host, "wrong": f"app:wrong@{host}"}[login]
    url = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    done = run_driver(app, _PROBE, {"MONGO_URL": url, "MONGO_DB": "probe"}, timeout=60)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    if login == "wrong":  # a wrong password fails the handshake, so even the ping cannot run
        assert "Authentication failed" in done.stderr or (line and json.loads(line[6:])["probe"] == "MISCONFIGURED"), \
            done.stderr[-800:]
        return
    assert line, done.stdout[-800:] + done.stderr[-800:]
    out = json.loads(line[len("RESULT"):])
    assert out["ping"] == 1.0
    assert out["probe"] == ("OK" if login == "right" else "MISCONFIGURED")
