"""A subscription that halts on a quiet feed sees `ops retry` within seconds, not at the next
event: the halt ends the read at once and the runner waits for the repair."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import types
from dataclasses import dataclass

from esdm2python.runtime import keyed
from esdm2python.runtime import subscriptions as rule
from support import ADAPTERS, files
from test_status_oldest_event import _Statuses


@dataclass(frozen=True)
class _Fed:
    position: int
    event: object


CONNECTED = object()  # a sign of life: any item that is not a Fed


class _Event:
    def __init__(self, position: int) -> None:
        self.id = str(position)
        self.position = position
        self.type = "thing-happened"


def _feed_module(monkeypatch, registry, observe):
    cursor = types.ModuleType("shared.cursor")
    cursor.REGISTRY = registry
    cursor.load = lambda sid: None
    cursor.save = lambda sid, position: None
    store = types.ModuleType("shared.store")
    store.observe = observe
    events = types.ModuleType("shared.events")
    events.Fed = _Fed
    shared = types.ModuleType("shared")
    shared.cursor, shared.keyed, shared.store, shared.subscriptions = cursor, keyed, store, rule
    shared.events = events
    for name, module in {"shared": shared, "shared.cursor": cursor, "shared.keyed": keyed, "shared.events": events,
                         "shared.store": store, "shared.subscriptions": rule}.items():
        monkeypatch.setitem(sys.modules, name, module)
    feed = types.ModuleType("shared.feed")
    monkeypatch.setitem(sys.modules, "shared.feed", feed)
    exec(compile(files(ADAPTERS[0], "todo")["shared/feed.py"], "shared/feed.py", "exec"), feed.__dict__)
    return feed


def test_a_halt_on_a_quiet_feed_is_repaired_without_a_new_event(monkeypatch):
    # catches a read loop that looks at the halt only when the next event arrives
    statuses = _Statuses()
    registry = rule.Registry(statuses, sleep=lambda _wait: None)
    calls: list[float] = []

    async def observe(after, types):
        if after is None:
            yield _Fed(1, _Event(1))
        while True:  # a quiet feed: only signs of life
            await asyncio.sleep(0.05)
            yield CONNECTED

    def handle(event):
        calls.append(time.monotonic())
        if len(calls) <= 3:
            raise RuntimeError("poison")

    feed = _feed_module(monkeypatch, registry, observe)
    subscription = feed.Subscription("x_1", frozenset({"thing-happened"}), handle, lambda event: "k")
    loop = asyncio.new_event_loop()
    task = loop.create_task(feed.run(subscription))

    def drive() -> None:
        try:
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            pass
        loop.run_until_complete(asyncio.sleep(0))  # let the cancelled read finish
        loop.close()

    runner = threading.Thread(target=drive, daemon=True)
    runner.start()
    deadline = time.monotonic() + 5
    while registry.halted("x_1") is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert registry.halted("x_1") is not None
    repaired = time.monotonic()
    registry.retry("x_1")
    while len(calls) < 4 and time.monotonic() < repaired + 10:
        time.sleep(0.05)
    loop.call_soon_threadsafe(task.cancel)
    runner.join(5)
    assert len(calls) == 4, "the retried event never ran again on a quiet feed"
    assert calls[3] - repaired < 10


def test_a_cursor_save_that_fails_is_tried_again_without_a_new_event():
    # catches a cursor save that stops for good after one error (a swallowed failure, or the
    # single-flight guard left set), so the cursor stays behind until the next event
    from concurrent.futures import ThreadPoolExecutor

    saved: list[int] = []
    failures = iter([RuntimeError("store away")])

    def save(position: int) -> None:
        error = next(failures, None)
        if error is not None:
            raise error
        saved.append(position)

    runner = keyed.Runner(save, ThreadPoolExecutor(max_workers=2))
    runner.submit(1, "k", lambda: True)
    deadline = time.monotonic() + 5
    while not saved and time.monotonic() < deadline:
        time.sleep(0.02)
    assert saved == [1]


def _call_failed():
    import ast

    source = files(ADAPTERS[0], "library")["shared/external.py"]
    node = next(n for n in ast.parse(source).body if isinstance(n, ast.ClassDef) and n.name == "CallFailed")
    scope: dict = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "external", "exec"), scope)
    return scope["CallFailed"]


def test_an_outbound_call_that_fails_keeps_the_cursor_before_its_event(monkeypatch):
    # catches an outbound handler that moves the cursor before the call (at-most-once), so a call
    # that delivered nothing is never sent again
    statuses = _Statuses()
    registry = rule.Registry(statuses, sleep=lambda _wait: None)
    saved: list[int] = []
    calls: list[int] = []
    call_failed = _call_failed()

    async def observe(after, types):
        if after is None:
            yield _Fed(1, _Event(1))
        while True:
            await asyncio.sleep(0.05)
            yield CONNECTED

    def handle(event):
        calls.append(event.position)
        if len(calls) == 1:
            raise call_failed("mailer.send failed after 3 attempt(s): connection refused", False)
        if len(calls) == 2:
            assert saved == [], "the cursor moved past a call that had not succeeded"

    feed = _feed_module(monkeypatch, registry, observe)
    monkeypatch.setattr(sys.modules["shared.cursor"], "save", lambda sid, position: saved.append(position))
    subscription = feed.Subscription("handler_h_1", frozenset({"thing-happened"}), handle, lambda event: "k")
    loop = asyncio.new_event_loop()
    task = loop.create_task(feed.run(subscription))
    runner = threading.Thread(target=lambda: _until_cancelled(loop, task), daemon=True)
    runner.start()
    deadline = time.monotonic() + 5
    while not saved and time.monotonic() < deadline:
        time.sleep(0.02)
    loop.call_soon_threadsafe(task.cancel)
    runner.join(5)
    assert calls == [1, 1] and saved[-1] == 1
    assert "failures" not in (statuses.get("handler_h_1") or {}) or not statuses.get("handler_h_1")["failures"]


def test_an_unreachable_receiver_is_transient_and_a_refusal_counts():
    # catches a failed call that always counts (an outage halts the handler) or never does
    call_failed = _call_failed()
    assert rule.is_transient(call_failed("x", False))
    assert not rule.is_transient(call_failed("x", True))


def _until_cancelled(loop, task) -> None:
    try:
        loop.run_until_complete(task)
    except asyncio.CancelledError:
        pass
    loop.run_until_complete(asyncio.sleep(0))
    loop.close()


def test_an_at_most_once_handler_runs_under_the_same_rule():
    # catches the at-most-once wiring that saved the cursor before the call and dropped a failure
    emitted = files(ADAPTERS[0], "library")
    assert "'delivery': 'at-most-once'" in emitted["shared/external.py"].replace('"', "'")
    for path in ("shared/feed.py", "shared/workers.py"):
        assert "at_most_once" not in emitted[path]


def test_a_halted_key_runs_none_of_its_later_queued_events():
    # catches a lane that runs the next queued event of the key while the halt takes effect, so
    # the later event is applied before the halted one and key order breaks after the repair
    from concurrent.futures import ThreadPoolExecutor

    started, release = threading.Event(), threading.Event()
    handled: list[int] = []

    def poison() -> bool:
        started.set()
        release.wait(5)
        return False  # the failure rule halted the subscription on this event

    def later() -> bool:
        handled.append(2)
        return True

    runner = keyed.Runner(lambda position: None, ThreadPoolExecutor(max_workers=4))
    assert runner.submit(1, "k", poison)
    started.wait(5)
    queued = runner.offer(2, "k", later)  # queued behind the poisoned event of the same key
    release.set()
    deadline = time.monotonic() + 2
    while not runner.halted and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)
    assert runner.halted and handled == [] and queued is not False
    assert runner.submit(3, "k", later) is False and handled == []


class _Keyed(_Event):
    def __init__(self, position: int, lane: str) -> None:
        super().__init__(position)
        self.lane = lane


def test_a_halt_while_another_lane_is_mid_write_resumes_after_the_repair(monkeypatch):
    # catches a lane whose stop is swallowed (it waits for ever), so the drain after the halt never
    # ends and the repaired subscription never handles its next event
    statuses = _Statuses()
    registry = rule.Registry(statuses, sleep=lambda _wait: None)
    history = [_Keyed(1, "a"), _Keyed(2, "b"), _Keyed(3, "b")]
    mid_write, release = threading.Event(), threading.Event()
    handled: list[int] = []
    poison = iter([RuntimeError("poison")] * 3)

    async def observe(after, types):
        for event in history:
            if after is None or event.position > after:
                yield _Fed(event.position, event)
        while True:
            await asyncio.sleep(0.05)
            yield CONNECTED

    def handle(event):
        if event.position == 1:
            mid_write.wait(5)
            error = next(poison, None)
            if error is not None:
                raise error
        if event.position == 2 and not release.is_set():
            mid_write.set()
            release.wait(5)  # the other lane is still writing its row when lane a halts
        handled.append(event.position)

    feed = _feed_module(monkeypatch, registry, observe)
    subscription = feed.Subscription("x_1", frozenset({"thing-happened"}), handle, lambda event: event.lane)
    loop = asyncio.new_event_loop()
    task = loop.create_task(feed.run(subscription))
    runner = threading.Thread(target=lambda: _until_cancelled(loop, task), daemon=True)
    runner.start()
    deadline = time.monotonic() + 5
    while registry.halted("x_1") is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert registry.halted("x_1") is not None and mid_write.is_set()
    release.set()
    registry.retry("x_1")
    deadline = time.monotonic() + 10
    while 3 not in handled and time.monotonic() < deadline:
        time.sleep(0.05)
    loop.call_soon_threadsafe(task.cancel)
    runner.join(5)
    assert 1 in handled and 3 in handled, handled
