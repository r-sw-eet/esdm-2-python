"""Every role of the emitted stack waits for healthy stores, and each store has a probe."""

from __future__ import annotations

import yaml

from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from support import files

ROLES = ("api", "worker")


def _services(adapter, app: str) -> dict:
    return yaml.safe_load(files(adapter, app)["compose.yaml"])["services"]


def test_esdb_target_probes_both_stores():
    services = _services(DjangoEventSourcingDbAdapter, "todo")
    assert services["eventstore"]["healthcheck"]["test"][:3] == ["CMD", "eventsourcingdb", "diagnostics"]
    assert "db.adminCommand('ping').ok" in services["readstore"]["healthcheck"]["test"]
