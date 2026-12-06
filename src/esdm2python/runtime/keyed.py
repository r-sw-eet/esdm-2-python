"""Keyed subscriptions: a reaction (a policy, a process manager's feed, an outbound handler) runs
its events stream by stream, up to IN_FLIGHT streams at once, so one command round trip per
event no longer caps how fast it follows the writes. The events of one key still run in feed order.

The cursor only moves over the gap-free prefix of handled events and is saved once per round
trip, not per event. When one stream halts, the cursor stops before that event, no new event
starts, and a restart after a fix delivers the handled events after it again (at least once).
"""

from __future__ import annotations

import functools
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from .subscriptions import error_text, stop_signal

IN_FLIGHT = 16
WINDOW = 1024  # taken-in events behind an unfinished one at most: bounds what a crash hands over again
SAVE_EVERY_MS = 100  # the cursor is written at most this often, and at the latest after it
SKIP = object()  # the key of an event the reaction does not read: it only moves the cursor


def apply(items: list, handle, pool: ThreadPoolExecutor, in_flight: int = IN_FLIGHT):
    """Run a batch of (position, key, item) stream by stream; `handle(item)` is False once its
    subscription halted on it. Returns the position of the first halted event, or None."""
    streams: dict = {}
    for position, key, item in items:
        streams.setdefault(key, []).append((position, item))
    queue = deque(streams.values())
    guard = threading.Lock()
    stop: list = []

    def worker() -> None:
        while True:
            with guard:
                if not queue:
                    return
                stream = queue.popleft()
            for position, item in stream:
                if not _handled(functools.partial(handle, item)):
                    with guard:
                        stop.append(position)
                    break

    for future in [pool.submit(worker) for _ in range(min(in_flight, len(queue)))]:
        future.result()
    return min(stop) if stop else None


def _handled(handle) -> bool:
    """The handle runs the failure rule; anything past it closes the event as halted, only the
    app's own shutdown ends the lane."""
    try:
        return bool(handle())
    except BaseException as error:
        if stop_signal(error):
            raise
        return False


def reached(positions: list[int], stop: int | None, end: int) -> int | None:
    """Where the cursor may move after a batch: `end` when nothing halted, else the last
    position before the first halted event (None when that is the first one)."""
    if stop is None:
        return end
    before = [p for p in positions if p < stop]
    return max(before) if before else None


@dataclass(frozen=True, eq=False)
class Ticket:
    """One event a subscription took in: its feed position and its lane key."""

    position: int
    key: object = None


class Window:
    """The positions a subscription has taken in, in feed order: the cursor may move only over
    the gap-free prefix of the handled ones."""

    def __init__(self) -> None:
        self.pending: deque[Ticket] = deque()  # in feed order
        self.finished: set[Ticket] = set()
        self.reached: int | None = None

    def admit(self, position: int, key=None) -> Ticket:
        ticket = Ticket(position, key)
        self.pending.append(ticket)
        return ticket

    def done(self, ticket: Ticket) -> int | None:
        """Mark a ticket handled; the new savable position when the gap-free prefix grew."""
        self.finished.add(ticket)
        before = self.reached
        while self.pending and self.pending[0] in self.finished:
            self.finished.discard(self.pending[0])
            self.reached = self.pending.popleft().position
        return self.reached if self.reached != before else None


class Lanes:
    """Tasks by key: one key's tasks run in order, other keys' side by side on the pool. `run(key)`
    works a lane until it is empty and removes it; the caller holds the lock around `queue`."""

    def __init__(self, pool: ThreadPoolExecutor, run) -> None:
        self.pool = pool
        self.run = run
        self.streams: dict = {}

    def queue(self, key, task) -> None:
        if key in self.streams:
            self.streams[key].append(task)
            return
        self.streams[key] = deque([task])
        self.pool.submit(self.run, key)


class Runner:
    """The streaming form for an observer that delivers one event at a time: `submit` returns at
    once unless IN_FLIGHT events are open, and False once the subscription halted."""

    def __init__(self, save, pool: ThreadPoolExecutor, in_flight: int = IN_FLIGHT) -> None:
        self.save = save
        self.pool = pool
        self.in_flight = in_flight
        self.cv = threading.Condition()
        self.open = 0
        self.halted = False
        self.halted_at: int | None = None  # the oldest position that halted
        self.window = Window()
        self.lanes = Lanes(pool, self._drain)
        self.saved: int | None = None
        self.saving = False
        self.last_save = 0.0
        self.flush_armed = False

    def _full(self) -> bool:
        return len(self.window.pending) >= WINDOW and not self.halted

    def skip(self, position: int, wait: bool = True) -> bool | None:
        """An event the reaction does not read: no thread, no handle, the cursor passes it. Without
        `wait`, None while the window is full."""
        with self.cv:
            while self._full():
                if not wait:
                    return None
                self.cv.wait()
            if self.halted:
                return False
            self.window.done(self.window.admit(position))
        self._save_later()
        return True

    @property
    def reached(self) -> int | None:
        return self.window.reached

    def offer(self, position: int, key, handle) -> bool | None:
        """`submit` without waiting: None while IN_FLIGHT events are open or the window is full, so an async feed
        hops to a thread only then, not once per event."""
        with self.cv:
            if (self.open >= self.in_flight and not self.halted) or self._full():
                return None
        return self.submit(position, key, handle)

    def submit(self, position: int, key, handle) -> bool:
        with self.cv:
            while (self.open >= self.in_flight and not self.halted) or self._full():
                self.cv.wait()
            if self.halted:
                return False
            self.open += 1
            self.lanes.queue(key, (self.window.admit(position, key), handle))
        return True

    def _drain(self, key) -> None:
        while True:
            with self.cv:
                stream = self.lanes.streams[key]
                if not stream:
                    del self.lanes.streams[key]
                    self.cv.notify_all()  # drain waits for the lanes to close, not only for open events
                    return
                entry, handle = stream[0]
                # an older event of another lane still runs: it does not pass the halted one
                skip = self.halted and entry.position > self.halted_at
            ok = False if skip else _handled(handle)
            with self.cv:
                stream.popleft()
                self.open -= 1
                if ok:
                    self.window.done(entry)
                else:
                    self.halted = True
                    self.halted_at = entry.position if self.halted_at is None else min(self.halted_at, entry.position)
                self.cv.notify_all()
            if ok:
                self._save()

    def _save_later(self) -> None:
        with self.cv:
            if self.flush_armed:
                return
            self.flush_armed = True
        timer = threading.Timer(SAVE_EVERY_MS / 1000, self._flush)
        timer.daemon = True
        timer.start()

    def _flush(self) -> None:
        with self.cv:
            self.flush_armed = False
        self._save(force=True)

    def _save(self, force: bool = False) -> None:
        with self.cv:
            if self.saving:
                return
            recent = time.monotonic() - self.last_save < SAVE_EVERY_MS / 1000
            if not recent or force:
                self.saving = True
        if recent and not force:
            self._save_later()
            return
        try:
            while True:
                with self.cv:
                    target = self.reached
                    if target is None or (self.saved is not None and target <= self.saved):
                        return
                self.save(target)
                with self.cv:
                    self.saved = target
                    self.last_save = time.monotonic()
        except Exception as error:  # the next handled event saves it
            print(f"keyed subscription: cursor not saved ({error_text(error)})", flush=True)
        finally:
            with self.cv:
                self.saving = False
                behind = self.reached is not None and (self.saved is None or self.reached > self.saved)
                self.cv.notify_all()
            if behind:  # moved while this round wrote: the timer writes the rest
                self._save_later()

    def drain(self) -> None:
        """Wait until every open event settled and the cursor is saved: before the feed is read again."""
        with self.cv:
            while self.open or self.lanes.streams:
                self.cv.wait()
        self._save(force=True)
        with self.cv:
            while self.saving:
                self.cv.wait()
