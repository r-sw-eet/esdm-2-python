"""The status of a keyed subscription, which has several events in flight at once: the
statuses of two subscriptions stay apart, a keyed batch reports a halt once its other lanes
finished, and a slow write of an older status never lands over a halt (1002 sections 2 and 3).
Which lane's event is shown is in test_status_oldest_event.py."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from esdm2python.runtime import keyed
from esdm2python.runtime import subscriptions as rule
from support_b import Lost, Statuses, shown


def _failing(*errors):
    left = list(errors)

    def handle() -> None:
        if left:
            raise left.pop(0)

    return handle


def _always(error):
    def handle() -> None:
        raise error

    return handle


def test_the_statuses_of_two_subscriptions_stay_apart():
    # catches one status slot for the whole worker: one subscription's halt shown on another
    registry = rule.Registry(Statuses(), sleep=lambda seconds: None)
    assert registry.handle_or_halt("loans_1", "7", "loan-opened", _always(KeyError("a"))) is False
    assert registry.handle_or_halt("fines_1", "8", "fine-charged", _failing(Lost())) is True
    assert shown(registry.statuses, "loans_1") == ("halted", "7")
    assert shown(registry.statuses, "fines_1") == ("running", None)


def test_a_keyed_batch_reports_the_halt_after_its_other_streams_finished():
    # the path of a keyed step: lane "a" halts while lane "b" still retries, then passes
    registry = rule.Registry(Statuses(), sleep=lambda seconds: None)
    halted = threading.Event()
    handles = {"a": _always(KeyError("rowKey")), "b": _failing(Lost())}

    def handle(key: str) -> bool:
        if key == "b":
            assert halted.wait(5)
        ok = registry.handle_or_halt("loans_1", {"a": "1", "b": "2"}[key], "loan-opened", handles[key])
        if key == "a":
            halted.set()
        return ok

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert keyed.apply([(1, "a", "a"), (2, "b", "b")], handle, pool) == 1
    assert shown(registry.statuses, "loans_1") == ("halted", "1")


def test_the_store_ends_with_the_halt_when_an_older_retry_write_overlaps_it():
    # catches a slow write of a retry status landing after the halt it preceded
    class Slow(Statuses):
        def __init__(self) -> None:
            super().__init__()
            self.first = threading.Event()
            self.release = threading.Event()

        def put(self, sid, fields, unset=()) -> None:
            if fields.get("state") == "retrying" and not self.first.is_set():
                self.first.set()
                assert self.release.wait(5)
            super().put(sid, fields, unset)

    statuses = Slow()
    registry = rule.Registry(statuses, sleep=lambda seconds: None)
    retrying = threading.Thread(target=registry.handle_or_halt, args=("loans_1", "8", "loan-opened", _failing(Lost())))
    retrying.start()
    assert statuses.first.wait(5)  # the retry status of event 8 is being written
    assert registry.handle_or_halt("loans_1", "7", "loan-opened", _always(KeyError("a"))) is False
    statuses.release.set()
    retrying.join(5)
    assert shown(statuses, "loans_1") == ("halted", "7")
