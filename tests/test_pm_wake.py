"""The process engine rounds (blueprint: TICK_MS 250 safety poll plus the exact-due wake): a round
runs at the earliest due timer, not on the next poll, a save that brings the earliest due time
forward re-arms the wake, and between them the engine polls every 250 ms, not faster. Older
records without `next_due` get it before the first round."""

from __future__ import annotations

import json

import support
from esdm2python.adapters.django import DjangoEventSourcingAdapter

_DRIVER = """
import asyncio, datetime as dt, json, threading, time, types
from shared.management.commands import worker

start = time.monotonic()
now = dt.datetime.now(dt.timezone.utc)
calls = []
due = {"at": now + dt.timedelta(seconds=0.6)}
engine = types.SimpleNamespace(TICK_MS=250, WOKEN=threading.Event())
engine.tick = lambda: calls.append(round(time.monotonic() - start, 3))
engine.earliest_due = lambda: due["at"]

def save_brings_it_forward():
    time.sleep(0.3)
    due["at"] = now + dt.timedelta(seconds=0.36)
    engine.WOKEN.set()

threading.Thread(target=save_brings_it_forward, daemon=True).start()

async def go():
    task = asyncio.create_task(worker._tick(engine))
    await asyncio.sleep(0.45)
    due["at"] = now + dt.timedelta(seconds=0.6)
    await asyncio.sleep(0.25)
    due["at"] = None
    await asyncio.sleep(0.8)
    task.cancel()

asyncio.run(go())
print("RESULT " + json.dumps(calls), flush=True)
"""


def test_the_engine_wakes_at_the_due_time_and_polls_every_250_ms(tmp_path):
    app = support.write(tmp_path, support.files(DjangoEventSourcingAdapter, "trials"))
    done = support.run_driver(app, _DRIVER, {**support.store_env(DjangoEventSourcingAdapter), "APP_ROLE": "worker"}
                              if support.PG else {}, timeout=60)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT ")), "")
    assert line, done.stdout[-1500:] + done.stderr[-3000:]
    calls = json.loads(line[len("RESULT "):])
    # the save at 0.3 s re-armed the wake to 0.36 s, before the 0.5 s poll
    assert any(0.36 <= c < 0.42 for c in calls), calls
    # the wake at 0.6 s, between the polls at 0.5 and 0.75 s
    assert any(0.6 <= c < 0.66 for c in calls), calls
    # with nothing due, a round every 250 ms: 3 or 4 over the last 0.8 s (a 100 ms poll makes 8)
    late = [c for c in calls if c >= 0.7]
    assert 3 <= len(late) <= 4, calls


_BACKFILL = """
import datetime as dt, json
from shared import workers
from shared.mongo import get_db
get_db()[workers.collection("loan-watch")].insert_one(
    {"_id": "L9", "key": "L9", "state": {}, "position": 3, "outbox": [],
     "timers": {"remind": {"armingId": "L9:remind:1", "due": "2026-01-01T00:00:00+00:00"}}})
store = workers.InstanceStore("loan-watch")
due = [r["_id"] for r in store.due(dt.datetime.now(dt.timezone.utc))]
print("RESULT " + json.dumps({"due": due, "earliest": workers.earliest_due().isoformat()}), flush=True)
"""


@support.needs_pg
def test_an_older_record_without_next_due_gets_it_before_the_first_round(tmp_path):
    # catches a tick that selects on next_due while an older release's record lacks it: never fires
    app = support.write(tmp_path, support.files(DjangoEventSourcingAdapter, "library"))
    done = support.run_driver(app, _BACKFILL, support.store_env(DjangoEventSourcingAdapter), timeout=60)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT ")), "")
    assert line, done.stdout[-1500:] + done.stderr[-3000:]
    assert json.loads(line[len("RESULT "):]) == {"due": ["L9"], "earliest": "2026-01-01T00:00:00+00:00"}
