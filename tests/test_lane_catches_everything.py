"""A subscription lane never dies silently (blueprint R6-4): whatever a handler throws, also a
BaseException that is no Exception, is an attempt of its event under the failure rule and the
event is closed (done or halted); an interrupt or stop that is not the app's own shutdown is a
transient failure and is retried; only the shutdown itself ends the lane."""

from __future__ import annotations

import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import support_b

from esdm2python.runtime import keyed
from esdm2python.runtime import subscriptions as rule


class Crash(BaseException):
    """No Exception: to the lane what an Error is in Java or a panic in Rust."""


def _crash() -> bool:
    raise Crash("the handler crashed")


def test_a_handler_that_throws_a_base_exception_counts_and_halts_after_three():
    # catches a rule that catches only Exception: the crash leaves the lane and nothing counts it
    registry, _ = support_b.registry(rule)
    calls = []

    def handle() -> None:
        calls.append(1)
        _crash()

    assert registry.handle_or_halt("pm_x_1", "7", "opened", handle) is False
    assert len(calls) == rule.DETERMINISTIC_ATTEMPTS
    assert support_b.shown(registry.statuses, "pm_x_1") == ("halted", "7")


@pytest.mark.parametrize("signal", [KeyboardInterrupt, SystemExit])
def test_a_stray_interrupt_is_transient_and_retried(signal):
    # catches an interrupt that is not the shutdown ending the lane, or counting toward a halt
    registry, _ = support_b.registry(rule)
    calls = []

    def handle() -> None:
        calls.append(1)
        if len(calls) <= rule.DETERMINISTIC_ATTEMPTS + 1:
            raise signal()

    assert registry.handle_or_halt("pm_x_1", "7", "opened", handle) is True
    assert len(calls) == rule.DETERMINISTIC_ATTEMPTS + 2


def test_the_app_shutdown_ends_the_lane():
    # catches a lane that swallows the worker's own stop
    registry, _ = support_b.registry(rule)
    rule.STOPPING.set()
    try:
        with pytest.raises(SystemExit):
            registry.handle_or_halt("pm_x_1", "7", "opened", lambda: sys.exit(0))
    finally:
        rule.STOPPING.clear()


def test_a_lane_whose_handle_throws_past_the_rule_closes_the_event():
    # catches a lane thread that dies on a BaseException without closing its event: drain never returns
    saved: list[int] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        runner = keyed.Runner(saved.append, pool)
        assert runner.submit(1, "a", _crash)
        drained = threading.Thread(target=runner.drain, daemon=True)
        drained.start()
        drained.join(timeout=2)
        assert not drained.is_alive()
        assert (runner.halted, runner.halted_at, runner.open) == (True, 1, 0)


def test_a_batch_whose_handle_throws_past_the_rule_stops_at_that_event():
    # catches the batch form letting the crash out of the round instead of stopping at the event
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert keyed.apply([(1, "a", 1), (2, "b", 2)], lambda item: item == 2 or _crash(), pool) == 1
