"""A policy's lane is the subject its command acts on, not the stream its event came from
(1002 section 9): two fines of one reader come from two fine streams and both block that reader,
so they run one after the other in feed order, while another reader's fine runs beside them.
A policy whose create mints its subject acts on a subject no other event can target, so nothing
orders its sources against each other: it runs one lane per source, sources side by side.
The emitted feed runs the emitted policy keys here; the store and the cursor are fakes."""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from support import ADAPTERS, files
from support_a import InProcess, MemoryStore, write_files

CHARGED, PAID, CATALOGED = "library.fine.fine-charged", "library.fine.fine-paid", "library.title.title-cataloged"


class Recorder:
    """The first event of lane r1 stays open until an event of lane r2 ran, so r2 can only
    end first when the two lanes run side by side."""

    def __init__(self, lanes: dict[int, str]) -> None:
        self.lanes, self.log, self.lock = lanes, [], threading.Lock()
        self.other_ran, self.first = threading.Event(), min(p for p, lane in lanes.items() if lane == "r1")

    def handle(self, event) -> None:
        lane = self.lanes[event.position]
        with self.lock:
            self.log.append(("start", event.position, lane))
        if event.position == self.first:
            self.other_ran.wait(3)
        elif lane == "r2":
            self.other_ran.set()
        with self.lock:
            self.log.append(("end", event.position, lane))


def _event(events, position: int, kind: str, subject: str, data: dict):
    return events.StoreEvent(str(position), position, kind, subject, data, dt.datetime.now(dt.timezone.utc))


def _run(feed, sid: str, types: set, key, recorder: Recorder, stream: list) -> None:
    """Feed `stream` through the emitted runner until every handled event ended."""
    handled = sum(1 for e in stream if e.type in types and key(e) is not feed.keyed.SKIP)

    async def observe(after, wanted):
        for event in stream:
            yield feed.Fed(event.position, event)
        while len([entry for entry in recorder.log if entry[0] == "end"]) < handled:
            await asyncio.sleep(0.02)
        raise asyncio.CancelledError

    registry = SimpleNamespace(handle_or_halt=lambda _sid, _id, _type, run: run() or True,
                               read_passed=lambda *a: None)
    feed.store = SimpleNamespace(observe=observe)
    feed.cursor = SimpleNamespace(REGISTRY=registry, load=lambda _sid: None, save=lambda _sid, _p: None)
    subscription = feed.Subscription(sid, frozenset(types), recorder.handle, key)
    with ThreadPoolExecutor(8) as pool, pytest.raises(asyncio.CancelledError):
        asyncio.run(feed._feed(subscription, pool))


def _in_turn(log: list) -> bool:
    """Whether the first two events of lane r1 ran one after the other, in feed order."""
    r1 = [(kind, position) for kind, position, lane in log if lane == "r1"]
    first, second = sorted({position for _, position in r1})[:2]
    return r1[:4] == [("start", first), ("end", first), ("start", second), ("end", second)]


def _beside(log: list) -> bool:
    """Whether lane r2 ended while the first event of lane r1 was still open."""
    first = min(position for _, position, lane in log if lane == "r1")
    other = next(position for _, position, lane in log if lane == "r2")
    return log.index(("end", other, "r2")) < log.index(("end", first, "r1"))


@pytest.fixture(params=ADAPTERS, ids=["python", "python-esdb"])
def library(tmp_path, request):
    with InProcess(write_files(tmp_path / "app", files(request.param, "library")), MemoryStore()) as app:
        yield app


def test_two_source_subjects_feeding_one_target_keep_feed_order(library):
    feed, events, policies = library.module("shared.feed"), library.module("shared.events"), library.module("policies")
    fees = [
        _event(events, 0, CHARGED, "/fine/f1", {"id": "f1", "readerId": "r1"}),
        _event(events, 1, CHARGED, "/fine/f2", {"id": "f2", "readerId": "r1"}),
        _event(events, 2, CHARGED, "/fine/f3", {"id": "f3", "readerId": "r2"}),
        _event(events, 3, PAID, "/fine/f1", {"id": "f1", "readerId": "r1"}),
    ]
    recorder = Recorder({0: "r1", 1: "r1", 2: "r2"})
    _run(feed, "policy_block_on_fee_1", {CHARGED}, policies.key_block_on_fee, recorder, fees)
    # catches a lane per source stream: the second fine of r1 ran while the first was open
    assert _in_turn(recorder.log), recorder.log
    # another target still runs beside it
    assert _beside(recorder.log), recorder.log
    # the fine-paid event is not this policy's: it passes the cursor without a handle
    assert sorted({position for _, position, _ in recorder.log}) == [0, 1, 2]


def test_a_policy_that_mints_its_subject_runs_its_sources_side_by_side(library):
    feed, events, policies = library.module("shared.feed"), library.module("shared.events"), library.module("policies")
    titles = [
        _event(events, 0, CATALOGED, "/title/t1", {"id": "t1"}),
        _event(events, 1, CATALOGED, "/title/t2", {"id": "t2"}),
        _event(events, 2, CATALOGED, "/title/t1", {"id": "t1"}),
    ]
    recorder = Recorder({0: "r1", 1: "r2", 2: "r1"})
    _run(feed, "policy_stock_first_copy_1", {CATALOGED}, policies.key_stock_first_copy, recorder, titles)
    # catches one lane for a policy that mints its subject: its sources waited for each other
    assert _beside(recorder.log), recorder.log
    # one source of a minting policy stays in feed order
    assert _in_turn(recorder.log), recorder.log


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_every_policy_names_its_own_lane(adapter):
    worker = files(adapter, "library")["shared/management/commands/worker.py"]
    lines = [line for line in worker.splitlines() if "policies.on_" in line]
    assert len(lines) == 4
    for line in lines:
        name = line.split("policies.on_", 1)[1].split(",", 1)[0]
        assert f"policies.key_{name})" in line, line
