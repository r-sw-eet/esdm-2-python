"""The emitted compose stack survives a restart: every long-running service comes back, the
event store keeps its events in a volume (a cursor never points past what the store holds),
and every store's healthcheck probes at the family's cadence. Each test names the wrong stack
it catches."""

from __future__ import annotations

import re

import pytest
import yaml

from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from support import ADAPTERS, files

TARGETS = pytest.mark.parametrize("adapter", ADAPTERS)
APPS = pytest.mark.parametrize("app", ["todo", "library", "external-systems"])
CADENCE = {"interval": "30s", "timeout": "5s", "retries": 3, "start_period": "120s", "start_interval": "1s"}


def _compose(adapter, app: str) -> dict:
    return yaml.safe_load(files(adapter, app)["compose.yaml"])


@TARGETS
@APPS
def test_every_service_comes_back_after_a_crash_or_a_reboot(adapter, app):
    # catches an api or a store without a restart policy: one crash and it stays down
    services = _compose(adapter, app)["services"]
    assert {"api", "worker"} <= set(services)
    assert {name: svc.get("restart") for name, svc in services.items()} == {name: "unless-stopped" for name in services}


@TARGETS
@APPS
def test_every_store_healthcheck_probes_at_the_family_cadence(adapter, app):
    # catches the 3 s / 20 tries probe of the database, which reports a short pause as unhealthy late
    # or never, and a worker heartbeat check on a cadence of its own
    services = _compose(adapter, app)["services"]
    for name in ("eventstore", "readstore", "worker"):
        check = services[name]["healthcheck"]
        assert {key: check.get(key) for key in CADENCE} == CADENCE, name


@TARGETS
@APPS
def test_the_worker_is_alive_while_it_runs_even_with_a_halt(adapter, app):
    # catches a worker healthcheck on `ops status`: a halt would mark it unhealthy and restart it
    worker = _compose(adapter, app)["services"]["worker"]
    assert worker["healthcheck"]["test"] == ["CMD", "ops", "status", "--alive"]
    assert "ports" not in worker


@TARGETS
@APPS
def test_both_stores_keep_their_data_in_volumes(adapter, app):
    # catches a store on its container's own disk: a recreated container forgets every event and cursor
    doc = _compose(adapter, app)
    for name in ("eventstore", "readstore"):
        volume = doc["services"][name]["volumes"][0].split(":", 1)[0]
        assert volume in doc["volumes"], name


@APPS
def test_the_event_store_keeps_its_events_across_a_restart(app):
    # catches --data-directory-temporary: a restarted store is empty while the cursors point past its end
    doc = _compose(DjangoEventSourcingDbAdapter, app)
    esdb = doc["services"]["eventstore"]
    assert "--data-directory-temporary" not in esdb["command"]
    directory = next(arg.split("=", 1)[1] for arg in esdb["command"] if arg.startswith("--data-directory="))
    volume = next(v.split(":", 1)[0] for v in esdb["volumes"] if v.split(":", 1)[1] == directory)
    assert volume in doc["volumes"]


def test_one_api_token_reaches_the_store_its_probe_and_both_roles():
    # catches a token the store refuses for a kept data directory (under 32 characters), or one side left on the old one
    emitted = files(DjangoEventSourcingDbAdapter, "library")
    services = yaml.safe_load(emitted["compose.yaml"])["services"]
    token = next(arg.split("=", 1)[1] for arg in services["eventstore"]["command"] if arg.startswith("--api-token="))
    assert len(token) >= 32
    probe = services["eventstore"]["healthcheck"]["test"]
    assert probe[probe.index("--api-token") + 1] == token
    assert services["api"]["environment"]["ESDB_API_TOKEN"] == token
    assert services["worker"]["environment"]["ESDB_API_TOKEN"] == token
    assert re.search(r'os\.environ\.get\("ESDB_API_TOKEN", "([^"]+)"\)', emitted["shared/store.py"]).group(1) == token
    assert f"ESDB_API_TOKEN={token}" in emitted[".env.example"]


@TARGETS
def test_the_makefile_teardown_removes_volumes_and_orphans(adapter):
    # catches `down` without --remove-orphans: a renamed service keeps running with its anonymous volumes
    makefile = files(adapter, "todo")["Makefile"]
    assert re.search(r"^down:\n\tdocker compose down -v --remove-orphans$", makefile, re.M), makefile
