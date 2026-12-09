"""Keyed subscriptions: a reaction (a policy, a process manager's feed, an outbound handler) runs
its events stream by stream, up to IN_FLIGHT streams at once, so one command round trip per
event no longer caps how fast it follows the writes. The events of one key still run in feed order.

The cursor only moves over the gap-free prefix of handled events and is saved once per round
trip, not per event. When one stream halts, the cursor stops before that event and nothing starts
or is tried again; after the repair the events behind the cursor come again (at least once).
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from .subscriptions import describe, stop_signal

log = logging.getLogger("subscriptions")

IN_FLIGHT = 16
# no further event is taken in once the payloads in the window reach this: waiting events stay in memory
WINDOW_BYTES = 67_108_864
WINDOW = 1024  # taken-in events behind an unfinished one at most: bounds what a crash hands over again
SAVE_EVERY_MS = 100  # the cursor is written at most this often, and at the latest after it
SKIP = object()  # the key of an event the reaction does not read: it only moves the cursor


@dataclass(frozen=True, eq=False)
class Ticket:
    """One event a subscription took in: its feed position, its hash in the store and the size of its payload."""

    position: int
    hash: str | None = None
    bytes: int = 0


class Window:
    """The positions a subscription has taken in, in feed order: the cursor may move only over
    the gap-free prefix of the handled ones."""

    def __init__(self, start: int | None = None, last: dict | None = None) -> None:
        self.pending: deque[Ticket] = deque()  # in feed order
        self.finished: set[Ticket] = set()
        self.held = 0  # payload bytes from the oldest open event on
        self.reached = start
        self.last = last  # {id, hash} of the newest event of the prefix whose hash is known

    @property
    def full(self) -> bool:
        return len(self.pending) > WINDOW or self.held >= WINDOW_BYTES

    def admit(self, position: int, hash: str | None = None, bytes: int = 0) -> Ticket:
        ticket = Ticket(position, hash, bytes)
        self.pending.append(ticket)
        self.held += bytes
        return ticket

    def done(self, ticket: Ticket) -> int | None:
        """Mark a ticket handled; the new savable position when the gap-free prefix grew."""
        self.finished.add(ticket)
        before = self.reached
        while self.pending and self.pending[0] in self.finished:
            first = self.pending.popleft()
            self.finished.discard(first)
            self.held -= first.bytes
            self.reached = first.position
            if first.hash is not None:
                self.last = {"id": str(first.position), "hash": first.hash}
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
    """One run of a subscription, from its start to its halt or the stop of the worker: `submit` returns at
    once unless IN_FLIGHT keys are in work or the window is full, and False once the run ended. `handle`
    runs the failure rule and answers whether the event is done; what it raises ends the run as `broken`."""

    def __init__(self, save, pool: ThreadPoolExecutor, in_flight: int = IN_FLIGHT, start: int | None = None,
                 last: dict | None = None, skipped=(), on_end=lambda: None) -> None:
        self.save = save
        self.pool = pool
        self.in_flight = in_flight
        self.on_end = on_end
        self.cv = threading.Condition()
        self.ended = False
        self.broken: BaseException | None = None
        self.window = Window(start, last)
        self.skipped = set(skipped)  # the events `ops skip` named that the saved cursor has not passed
        self.lanes = Lanes(pool, self._drain)
        self.saved: int | None = start
        self.saving = False
        self.last_save = 0.0
        self.flush_armed = False

    @property
    def reached(self) -> int | None:
        return self.window.reached

    def end(self) -> None:
        """Nothing starts any more: the events not handled yet stay behind the cursor."""
        with self.cv:
            first, self.ended = not self.ended, True
            self.cv.notify_all()
        if first:
            self.on_end()

    def _room(self, key) -> bool:
        busy = key is not SKIP and key not in self.lanes.streams and len(self.lanes.streams) >= self.in_flight
        return self.ended or not (busy or self.window.full)

    def skip(self, position: int, hash: str | None = None, bytes: int = 0, wait: bool = True) -> bool | None:
        """An event the subscription has nothing to do for: no thread, no handle, the cursor passes it.
        Without `wait`, None while the window is full."""
        with self.cv:
            while not self._room(SKIP):
                if not wait:
                    return None
                self.cv.wait()
            if self.ended:
                return False
            self.window.done(self.window.admit(position, hash, bytes))
        self._save_later()
        return True

    def submit(self, position: int, key, handle, hash: str | None = None, bytes: int = 0,
               wait: bool = True) -> bool | None:
        """Without `wait`, None while there is no room, so an async feed hops to a thread only then."""
        with self.cv:
            while not self._room(key):
                if not wait:
                    return None
                self.cv.wait()
            if self.ended:
                return False
            self.lanes.queue(key, (self.window.admit(position, hash, bytes), handle))
        return True

    def _drain(self, key) -> None:
        while True:
            with self.cv:
                stream = self.lanes.streams[key]
                if not stream or self.ended:
                    del self.lanes.streams[key]
                    self.cv.notify_all()
                    return
                ticket, handle = stream[0]
            done = self._handled(handle)
            with self.cv:
                stream.popleft()
                if done:
                    self.window.done(ticket)
                self.cv.notify_all()
            if done:
                self._save()
            else:
                self.end()

    def _handled(self, handle) -> bool:
        try:
            return bool(handle())
        except BaseException as error:
            if not stop_signal(error):
                self.broken = error
            return False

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
                    target, last = self.reached, self.window.last
                    if target is None or (self.saved is not None and target <= self.saved):
                        return
                    passed = [event for event in self.skipped if int(event) <= target]
                self.save(target, last, passed)
                with self.cv:
                    self.saved = target
                    self.skipped.difference_update(passed)
                    self.last_save = time.monotonic()
        except Exception as error:  # the next handled event saves it
            log.warning("subscription cursor not saved (%s)", describe(error))
        finally:
            with self.cv:
                self.saving = False
                behind = self.reached is not None and (self.saved is None or self.reached > self.saved)
                self.cv.notify_all()
            if behind:  # moved while this round wrote: the timer writes the rest
                self._save_later()

    def drain(self, until: float | None = None) -> None:
        """Wait until every running event settled, at most `until` (a monotonic time), and save the cursor
        over what is done."""
        with self.cv:
            while self.lanes.streams and (until is None or time.monotonic() < until):
                self.cv.wait(None if until is None else max(0.0, until - time.monotonic()))
        self._save(force=True)
        with self.cv:
            while self.saving:
                self.cv.wait()
