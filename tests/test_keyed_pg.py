"""A keyed policy on the PostgreSQL target, against real stores: it runs many targets at once
(each fine blocks its own reader), its cursor stops before a halted event while the other lanes
go on, and after the fix (`ops retry`) every event runs exactly once, also those it had handled
past the halt. Needs ESDM2PYTHON_TEST_PG and ESDM2PYTHON_TEST_MONGO."""

from __future__ import annotations

import json

import pytest

from esdm2python.adapters.django import DjangoEventSourcingAdapter
from support import files, needs_pg, run_driver, store_env, write

pytestmark = needs_pg

DRIVER = r'''
import asyncio, collections, dataclasses, json, threading, time
from django.core.management import call_command
call_command("boot")
from shared import cursor, feed, store
from shared.management.commands.worker import SUBSCRIPTIONS
from shared.runtime import get_app
from members import domain as members
from fines import domain as fines_domain

cursor.ensure()
cursor.REGISTRY.sleep = lambda seconds: None
sub = next(s for s in SUBSCRIPTIONS if s.id == "policy_block_on_fee_1")
lock = threading.Lock()
busy = {"now": 0, "most": 0}
broken = {"on": True}


def handle(event):
    if broken["on"] and event.data["amount"] == 13:
        raise ValueError("a bug in the policy")
    with lock:
        busy["now"] += 1
        busy["most"] = max(busy["most"], busy["now"])
    try:
        time.sleep(0.03)
        sub.handle(event)
    finally:
        with lock:
            busy["now"] -= 1


patched = dataclasses.replace(sub, handle=handle)
app = get_app()
readers, fines = [], []
for i in range(40):
    readers.append(app.run_register_reader(f"r{i}", f"r{i}@example.org"))
    app.run_issue_card(readers[i], f"card{i}", "2030-01-01")
for i in range(40):
    fines.append(app.run_charge_fine(readers[i], f"loan{i}", 13 if i == 6 else 5))
head = store.head()


def blocks():
    rows = store._execute("SELECT subject, count(*) FROM eventstore WHERE type = %s GROUP BY subject",
                          (members.READER_BLOCKED,))
    found = collections.Counter({subject: int(n) for subject, n in rows})
    return [found[members.reader.subject(r)] for r in readers]


async def run_until(done, timeout=60):
    task = asyncio.create_task(feed.run(patched))
    deadline = time.time() + timeout
    while not done() and time.time() < deadline:
        await asyncio.sleep(0.1)
    task.cancel()
    try:
        await task
    except BaseException:
        pass
    return done()


halted = asyncio.run(run_until(lambda: cursor.REGISTRY.halted(sub.id) is not None and busy["now"] == 0))
status = cursor.REGISTRY.halted(sub.id)
cursor_at_halt = cursor.load(sub.id)
broken_position = int(store._execute("SELECT id FROM eventstore WHERE subject = %s", (fines_domain.fine.subject(fines[6]),))[0][0])
after_halt = blocks()
broken["on"] = False
cursor.REGISTRY.retry(sub.id)
finished = asyncio.run(run_until(lambda: cursor.load(sub.id) == head and cursor.REGISTRY.halted(sub.id) is None and sum(blocks()) == 40))
time.sleep(1)  # a second run of a handled event would show up here
print(json.dumps({
    "halted": halted, "status": status, "cursor_at_halt": cursor_at_halt, "broken_position": broken_position,
    "handled_past_halt": sum(1 for n in after_halt[7:] if n), "finished": finished,
    "blocks": blocks(), "most": busy["most"],
}, default=str))
'''


@pytest.fixture(scope="module")
def result(tmp_path_factory) -> dict:
    app = write(tmp_path_factory.mktemp("keyed"), files(DjangoEventSourcingAdapter, "library"))
    done = run_driver(app, DRIVER, {**store_env(DjangoEventSourcingAdapter), "APP_ROLE": "worker"})
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_a_keyed_policy_runs_targets_side_by_side(result):
    # catches a policy that handles one event at a time
    assert result["most"] > 1


def test_the_cursor_stops_before_the_halted_event(result):
    # catches a cursor that moves past a halted event because a later stream ran through
    assert result["halted"], result
    assert result["status"]["attempts"] == 3, result["status"]
    assert result["cursor_at_halt"] < result["broken_position"]
    assert result["handled_past_halt"] > 0  # the other streams went on


def test_after_the_fix_every_event_runs_exactly_once(result):
    # catches a retry that runs the events handled past the halt a second time
    assert result["finished"], result
    assert result["blocks"] == [1] * 40
