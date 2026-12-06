"""A worker process that is gone must not look like a running one: `ops status --alive` reads the
worker's heartbeat file, and the worker service restarts after a crash on both stores. The
running-stack side (a crashed worker comes back) is in test_search_stack.py."""

from __future__ import annotations

import os
import time

from pathlib import Path

import pytest
import yaml

from esdm2python.adapters.django import DjangoEventSourcingAdapter
from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from esdm2python.model import create_model, load_directory
from support import ADAPTERS, files


ROOT = Path(__file__).resolve().parents[1]


def _compose(adapter) -> dict:
    model = create_model(load_directory(ROOT / "examples/search/model"))
    files = adapter().generate(model, {}).files()
    [name] = [n for n in files if n.endswith("compose.yaml")]
    return yaml.safe_load(files[name])


def test_the_worker_service_restarts_after_a_crash_on_both_stores():
    # catches the worker that died on a start-up race and stayed down, so nothing was projected
    for adapter in (DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter):
        assert _compose(adapter)["services"]["worker"]["restart"] == "unless-stopped", adapter.__name__


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_ops_status_alive_reads_the_worker_heartbeat_file(emitted, adapter, tmp_path):
    # catches a liveness check that asked the stores (a halt or an outage restarted the worker)
    imp = emitted(files(adapter, "library"))
    app = imp("shared.app")
    app.HEARTBEAT = str(tmp_path / "alive")
    assert app.ops_alive() == (1, {"alive": False, "beat": None})
    (tmp_path / "alive").write_text("now")
    assert app.ops_alive()[0] == 0
    old = time.time() - app.HEARTBEAT_STALE_MS / 1000 - 5
    os.utime(tmp_path / "alive", (old, old))
    assert app.ops_alive()[0] == 1
    assert '"ops", "status", "--alive"' in files(adapter, "library")["compose.yaml"]
