"""A subscription's retry status is written once per outage (blueprint registry `retrying`): the
retries of one transient failure change nothing shown, so they write nothing; a new event, a new
count or a pass writes again."""

from __future__ import annotations

from esdm2python.runtime import subscriptions as rule
from support_c import MemStatuses


class CountingStatuses(MemStatuses):
    def __init__(self) -> None:
        super().__init__()
        self.puts = 0

    def put(self, sid, fields, unset):
        self.puts += 1
        super().put(sid, fields, unset)


def test_one_outage_writes_its_retry_status_once():
    statuses = CountingStatuses()
    registry = rule.Registry(statuses, sleep=lambda _: None)
    registry.register("titles_1")
    before = statuses.puts
    for _ in range(10):
        registry.retrying("titles_1", ("7", "read-after"), "ConnectionError: gone", 0)
    assert statuses.puts - before == 1
    row = statuses.get("titles_1")
    assert (row["state"], row["event_id"], row["attempts"]) == ("retrying", "7", 0)
    registry.retrying("titles_1", ("7", "read-after"), "ConnectionError: gone", 1)  # a new count shows
    assert statuses.puts - before == 2
    registry.passed("titles_1", ("7", "read-after"))
    registry.retrying("titles_1", ("7", "read-after"), "ConnectionError: gone again", 0)  # a new outage
    assert statuses.get("titles_1")["state"] == "retrying"
