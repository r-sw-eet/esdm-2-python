"""The emitted compose stack survives a restart: every long-running service comes back, the
event store keeps its events in a volume (a cursor never points past what the store holds),
and every store's healthcheck probes at the family's cadence. Each test names the wrong stack
it catches."""

from __future__ import annotations

import re

import pytest
import yaml

from support import ADAPTERS, files

TARGETS = pytest.mark.parametrize("adapter", ADAPTERS)
APPS = pytest.mark.parametrize("app", ["todo", "library", "external-systems"])
CADENCE = {"interval": "30s", "timeout": "5s", "retries": 3, "start_period": "120s", "start_interval": "1s"}


def _compose(adapter, app: str) -> dict:
    return yaml.safe_load(files(adapter, app)["compose.yaml"])


@TARGETS
def test_the_makefile_teardown_removes_volumes_and_orphans(adapter):
    # catches `down` without --remove-orphans: a renamed service keeps running with its anonymous volumes
    makefile = files(adapter, "todo")["Makefile"]
    assert re.search(r"^down:\n\tdocker compose down -v --remove-orphans$", makefile, re.M), makefile
