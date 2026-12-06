"""Every role of the emitted stack waits for healthy stores, and each store has a probe."""

from __future__ import annotations

import pytest
import yaml

from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from support import ADAPTERS, files

ROLES = ("api", "worker")


def _services(adapter, app: str) -> dict:
    return yaml.safe_load(files(adapter, app)["compose.yaml"])["services"]


@pytest.mark.parametrize("adapter", ADAPTERS)
@pytest.mark.parametrize("app", ["todo", "external-systems"])
def test_every_app_service_waits_for_healthy_stores(adapter, app):
    # catches a plain depends_on list: api and worker started while mongo still refused connections
    services = _services(adapter, app)
    stores = {name for name in services if name not in ROLES}
    assert stores == {"eventstore", "readstore"}
    for name in stores:
        assert services[name].get("healthcheck", {}).get("test"), f"{name} has no healthcheck"
    for name in ROLES:
        depends = services[name].get("depends_on")
        assert isinstance(depends, dict), f"{name}: depends_on carries no conditions"
        for store in stores:
            assert depends.get(store, {}).get("condition") == "service_healthy", f"{name} does not wait for {store}"


def test_esdb_target_probes_both_stores():
    services = _services(DjangoEventSourcingDbAdapter, "todo")
    assert services["eventstore"]["healthcheck"]["test"][:3] == ["CMD", "eventsourcingdb", "diagnostics"]
    assert "db.adminCommand('ping').ok" in services["readstore"]["healthcheck"]["test"]
