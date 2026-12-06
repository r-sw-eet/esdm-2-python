"""Keyed reactions (policies, process-manager feeds, outbound handlers): many streams at once,
one stream in order, and a cursor that only moves over the gap-free prefix of handled events.
A serial subscription with a cursor write per event put the library policies thousands of
events behind the writes."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from esdm2python.runtime import keyed
from support import ADAPTERS, files
from support_b import feed_app, run_feed


def _pause(seconds: float) -> None:
    # not time.sleep: another test may have replaced it for the whole process
    threading.Event().wait(seconds)


class Concurrency:
    def __init__(self, hold: float = 0.02) -> None:
        self.lock = threading.Lock()
        self.now = 0
        self.most = 0
        self.hold = hold

    def __enter__(self):
        with self.lock:
            self.now += 1
            self.most = max(self.most, self.now)

    def __exit__(self, *exc):
        _pause(self.hold)
        with self.lock:
            self.now -= 1
        return False


def test_apply_runs_streams_side_by_side_and_one_stream_in_order():
    # catches a serial runner (one event at a time) and a runner that reorders a stream
    seen: dict[str, list[int]] = {}
    guard = threading.Lock()
    busy = Concurrency()

    def handle(item) -> bool:
        key, position = item
        with busy:
            with guard:
                seen.setdefault(key, []).append(position)
        return True

    items = [(p, f"k{p % 8}", (f"k{p % 8}", p)) for p in range(1, 65)]
    with ThreadPoolExecutor(max_workers=16) as pool:
        assert keyed.apply(items, handle, pool) is None
    assert busy.most >= 4
    assert all(positions == sorted(positions) for positions in seen.values())
    assert sum(len(v) for v in seen.values()) == 64


def test_apply_stops_a_stream_at_its_halt_and_reports_the_first_halt():
    # catches a runner that goes on past a halted event of the same stream
    ran: list[int] = []

    def handle(position) -> bool:
        ran.append(position)
        return position not in (5, 9)

    items = [(p, "a" if p < 7 else "b", p) for p in range(1, 12)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        stop = keyed.apply(items, handle, pool)
    assert stop == 5
    assert 6 not in ran and 10 not in ran
    assert keyed.reached(list(range(1, 12)), stop, end=20) == 4
    assert keyed.reached([5, 6], 5, end=20) is None
    assert keyed.reached([1, 2], None, end=20) == 20


def test_the_runner_saves_only_the_gap_free_prefix():
    # catches a cursor saved at a later stream's event while an earlier one is still open
    saved: list[int] = []
    release = threading.Event()

    def slow() -> bool:
        release.wait(5)
        return True

    with ThreadPoolExecutor(max_workers=4) as pool:
        runner = keyed.Runner(saved.append, pool)
        assert runner.submit(1, "a", slow)
        assert runner.submit(2, "b", lambda: True)
        assert runner.submit(3, "b", lambda: True)
        _pause(0.1)
        assert saved == []  # 2 and 3 are done, 1 is not
        release.set()
        runner.drain()
    assert saved[-1] == 3
    assert saved == sorted(saved)


def test_the_runner_saves_once_per_round_trip_not_per_event():
    # catches a cursor write per handled event
    saved: list[int] = []

    def save(position: int) -> None:
        _pause(0.02)
        saved.append(position)

    with ThreadPoolExecutor(max_workers=16) as pool:
        runner = keyed.Runner(save, pool)
        for position in range(1, 201):
            runner.submit(position, position % 16, lambda: True)
        runner.drain()
    assert saved[-1] == 200
    assert len(saved) < 50


def test_an_unread_event_takes_no_thread_and_the_idle_cursor_still_lands():
    # catches every feed event sent through the pool (the ESDB process managers read "/"), and
    # a throttled cursor that stays behind once the feed goes quiet
    saved: list[int] = []
    handled: list[int] = []

    class Pool:
        def submit(self, fn, *args):
            handled.append(args[0])
            fn(*args)

    runner = keyed.Runner(saved.append, Pool())
    for position in range(1, 101):
        if position % 10 == 0:
            runner.submit(position, f"k{position}", lambda: True)
        else:
            assert runner.skip(position)
    assert len(handled) == 10
    assert len(saved) < 20
    _pause(keyed.SAVE_EVERY_MS / 1000 * 4)
    assert saved[-1] == 100


def test_a_skip_never_moves_the_cursor_past_an_open_event():
    # catches a skipped event that saves the cursor over an event still being handled
    saved: list[int] = []
    gate = threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        runner = keyed.Runner(saved.append, pool)
        runner.submit(1, "a", lambda: gate.wait(1) or True)
        runner.skip(2)
        runner.skip(3)
        _pause(keyed.SAVE_EVERY_MS / 1000 * 3)
        assert not saved or max(saved) < 1
        gate.set()
        runner.drain()
    assert saved[-1] == 3


def test_the_runner_stops_at_a_halt_and_keeps_the_cursor_before_it():
    # catches a halted subscription that still takes events or moves its cursor past the halt
    saved: list[int] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        runner = keyed.Runner(saved.append, pool)
        runner.submit(1, "a", lambda: True)
        runner.submit(2, "b", lambda: False)
        runner.drain()
        assert not runner.submit(3, "c", lambda: True)
    assert runner.halted
    assert saved == [1]


class _LateLaneLock(threading.Condition):
    """A lane thread that notified comes back for the lock late, so a waiter runs first."""

    def __init__(self) -> None:
        super().__init__()
        self.notified: set = set()

    def notify_all(self) -> None:
        super().notify_all()
        if threading.current_thread() is not threading.main_thread():
            self.notified.add(threading.get_ident())

    def __enter__(self):
        if threading.get_ident() in self.notified:
            self.notified.discard(threading.get_ident())
            _pause(0.1)
        return super().__enter__()


def test_drain_returns_when_the_last_lane_closes_after_the_waiter_woke():
    # catches a lane removed without a wake-up: drain saw it still open and waited for ever
    saved: list[int] = []
    gate = threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        runner = keyed.Runner(saved.append, pool)
        runner.cv = _LateLaneLock()
        runner.submit(1, "a", lambda: gate.wait(5))
        drained = threading.Thread(target=runner.drain, daemon=True)
        drained.start()
        _pause(0.1)
        gate.set()
        drained.join(3)
        assert not drained.is_alive()
    assert saved == [1]


def test_the_runner_caps_open_events():
    # catches a runner that reads the whole feed into memory while a stream is slow
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=4) as pool:
        runner = keyed.Runner(lambda position: None, pool, in_flight=3)
        for position in range(1, 4):
            runner.submit(position, "slow", lambda: release.wait(5) or True)
        blocked = threading.Thread(target=runner.submit, args=(4, "other", lambda: True))
        blocked.start()
        blocked.join(0.2)
        assert blocked.is_alive()
        release.set()
        blocked.join(5)
        runner.drain()
    assert runner.reached == 4


def test_an_offer_never_waits_and_declines_while_the_runner_is_full():
    # catches an async feed hopping to a thread per event, or an offer that blocks its loop
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=4) as pool:
        runner = keyed.Runner(lambda position: None, pool, in_flight=2)
        assert runner.offer(1, "a", lambda: release.wait(5) or True) is True
        assert runner.offer(2, "b", lambda: release.wait(5) or True) is True
        assert runner.offer(3, "c", lambda: True) is None  # full: the caller waits on a thread
        release.set()
        assert runner.submit(3, "c", lambda: True) is True
        runner.drain()
    assert runner.reached == 3


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_feed_runs_lanes_side_by_side_and_one_lane_in_order(emitted, adapter):
    # catches a feed that handles one event at a time (a slow lane held up every other one)
    feed, feed_module, _ = feed_app(emitted, adapter)
    for key, n in (("a", 0), ("b", 1), ("a", 2)):
        feed.event("library.fine.fine-charged", {"id": f"f{n}", "k": key})
    b_done = threading.Event()
    order: list[str] = []

    def handle(event) -> None:
        if event.id == "0":
            assert b_done.wait(5)  # lane a waits until lane b ran: they run side by side
        order.append(event.id)
        if event.id == "1":
            b_done.set()

    sub = feed_module.Subscription("fines_1", frozenset({"library.fine.fine-charged"}), handle, lambda e: e.data["k"])
    assert run_feed(feed_module, sub, lambda: len(order) == 3 and feed.cursors.get("fines_1") == 2)
    assert order == ["1", "0", "2"]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_event_a_reaction_does_not_read_only_moves_the_cursor(emitted, adapter):
    # catches every feed event handed to a thread and the handler, though the key says SKIP
    feed, feed_module, imp = feed_app(emitted, adapter)
    keyed_module = imp("shared.keyed")
    feed.event("library.fine.fine-charged", {"id": "f0", "skip": True})
    feed.event("library.fine.fine-charged", {"id": "f1"})
    handled: list[str] = []
    sub = feed_module.Subscription("fines_1", frozenset({"library.fine.fine-charged"}),
                                   lambda e: handled.append(e.id),
                                   lambda e: keyed_module.SKIP if e.data.get("skip") else e.data["id"])
    assert run_feed(feed_module, sub, lambda: feed.cursors.get("fines_1") == 1 and handled == ["1"])


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_every_reaction_is_a_keyed_subscription_of_the_worker(emitted, adapter):
    # catches policies, process-manager feeds or handlers wired outside the keyed runner
    imp = emitted(files(adapter, "library"))
    worker, policies, cursor = imp("shared.management.commands.worker"), imp("policies"), imp("shared.cursor")
    subs = {s.id: s for s in worker.SUBSCRIPTIONS}
    assert sorted(subs) == sorted(cursor.IDS)  # each declared subscription runs exactly once
    assert subs["policy_stock_first_copy_1"].key is policies.key_stock_first_copy
    events = imp("shared.events")
    other = events.StoreEvent(id="1", position=1, type="library.fine.fine-charged", subject="/fine/1", data={},
                         time=events.parse_time("2026-01-01T00:00:00Z"))
    assert policies.key_stock_first_copy(other) is imp("shared.keyed").SKIP
    for sid in ("pm_loan_watch_1", "handler_send_loan_reminder_1"):
        assert subs[sid].types and subs[sid].key is not None


def test_an_older_event_of_another_lane_still_runs_after_a_later_halt():
    # catches a halt that also drops older events still queued, so the cursor stays before them
    saved: list[int] = []
    halted = threading.Event()
    handled: list[int] = []

    def older() -> bool:
        halted.wait(2)  # lane b halts on event 2 first
        handled.append(1)
        return True

    def poison() -> bool:
        halted.set()
        return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        runner = keyed.Runner(saved.append, pool)
        runner.submit(1, "a", older)
        runner.submit(2, "b", poison)
        runner.drain()
    assert handled == [1] and saved == [1] and runner.halted
