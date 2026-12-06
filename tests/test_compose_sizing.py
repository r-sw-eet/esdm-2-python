"""Every app container gets the family share (blueprint section 4): cpus 2 and 1 GiB on api and
worker, the api told its share in APP_CPUS, HTTP processes sized from that share (never from the
host's core count, which a container still sees), and the api checked at the family cadence."""

from __future__ import annotations

import pytest
import yaml

from support import ADAPTERS, files

CADENCE = {"interval": "30s", "timeout": "5s", "retries": 3, "start_period": "120s", "start_interval": "1s"}


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_api_and_worker_carry_the_family_limits(adapter):
    services = yaml.safe_load(files(adapter, "library")["compose.yaml"])["services"]
    for role in ("api", "worker"):
        assert (services[role].get("cpus"), services[role].get("mem_limit")) == ("2", "1g"), role
    assert services["api"]["environment"]["APP_CPUS"] == "2"
    check = services["api"]["healthcheck"]
    assert "/health" in " ".join(check["test"])
    assert {k: check[k] for k in CADENCE} == CADENCE


@pytest.mark.parametrize("adapter", ADAPTERS)
@pytest.mark.parametrize(("cpus", "processes"), [("2", 2), ("1.5", 2), ("16", 8), (None, 1)])
def test_http_processes_follow_the_container_share(adapter, cpus, processes, monkeypatch):
    for name in ("WEB_CONCURRENCY", "APP_CPUS"):
        monkeypatch.delenv(name, raising=False)
    if cpus is not None:
        monkeypatch.setenv("APP_CPUS", cpus)
    scope: dict = {}
    exec(files(adapter, "library")["gunicorn.conf.py"], scope)
    assert scope["workers"] == processes
