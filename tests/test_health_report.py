"""The health report holds what nimbus's healthReport holds and nothing more: worker liveness is
the heartbeat file of `ops status --alive`, never a per-subscription mark in the read store."""

from __future__ import annotations

import pytest

from esdm2python.runtime import subscriptions as rule
from support import ADAPTERS, files


ROWS = [{"id": "a_1", "state": "running", "seen": "2000-01-01T00:00:00+00:00"},
        {"id": "b_1", "state": "halted", "event_id": "7", "event_type": "x", "error": "E", "attempts": 3}]


def test_the_health_body_has_no_worker_liveness_fields():
    # catches the extra stoppedSubscriptions / status.workers a stale `seen` mark produced
    body = rule.health(["a_1", "b_1"], ROWS, {"eventStore": "OK", "readStore": "OK"})
    assert set(body) == {"timestamp", "status", "haltedSubscriptions", "haltedProcesses", "degraded"}
    assert set(body["status"]) == {"httpApi", "eventStore", "readStore", "subscriptions", "processes"}
    assert [s["id"] for s in body["haltedSubscriptions"]] == ["b_1"]


def test_the_subscription_list_has_only_the_entries():
    assert set(rule.subscriptions(["a_1", "b_1"], ROWS)) == {"subscriptions"}


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_no_worker_writes_a_seen_mark(adapter):
    emitted = files(adapter, "search")
    assert not [p for p, text in emitted.items() if "keep_beating" in text or '"seen"' in text]
