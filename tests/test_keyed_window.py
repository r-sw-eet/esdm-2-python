"""WINDOW (blueprint, 1024): at most that many taken-in events sit behind an unfinished one, so a
crash hands over a bounded number to be handled again. The 1025th waits until the open one ends."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from esdm2python.runtime import keyed


def test_the_window_holds_at_most_1024_events_behind_an_open_one():
    assert keyed.WINDOW == 1024
    saved: list = []
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=keyed.IN_FLIGHT) as pool:
        runner = keyed.Runner(saved.append, pool)
        assert runner.submit(1, "slow", lambda: release.wait(10) or True)
        for position in range(2, 1025):  # 1023 more, on other keys or passed over
            if position % 2:
                assert runner.submit(position, f"k{position}", lambda: True)
            else:
                assert runner.skip(position)
        with runner.cv:  # every other one is handled: only the open first holds the window
            while runner.open > 1:
                runner.cv.wait(1)
        assert runner.offer(1025, "k1025", lambda: True) is None
        assert runner.skip(1025, wait=False) is None
        release.set()
        assert runner.submit(1025, "k1025", lambda: True)
        runner.drain()
    assert saved[-1] == 1025
