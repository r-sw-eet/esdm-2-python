"""Group commit on the PostgreSQL target (blueprint tricks: AppendQueue): concurrent appends
share one commit, at most APPEND_BATCH per transaction and one batch in flight, and every
append keeps its own per-item answer (a lost race, a refusal). Needs ESDM2PYTHON_TEST_PG
and ESDM2PYTHON_TEST_MONGO."""

from __future__ import annotations

import json

import pytest

from esdm2python.adapters.django import DjangoEventSourcingAdapter
from support import files, needs_pg, run_driver, store_env, write

pytestmark = needs_pg

DRIVER = r'''
import json
import threading
from django.core.management import call_command
call_command("boot")
from shared import store
from shared.runtime import get_app

app = get_app()
# the size of every batch the drain hands to the store (one statement, one commit each)
batches = []
_append_batch = store._append_batch
def counted(batch):
    batches.append(len(batch))
    _append_batch(batch)
store._append_batch = counted
# 30 plain creates (no boundary guard): they run through the shared append queue
results = {}
def one(i):
    try:
        app.run_charge_fine(f"R{i}", f"L{i}", 3)
        results[i] = "ok"
    except Exception as error:
        results[i] = type(error).__name__
threads = [threading.Thread(target=one, args=(i,)) for i in range(30)]
for t in threads: t.start()
for t in threads: t.join()
stats = {"appends": sum(batches), "flushes": len(batches), "largest": max(batches)}

# per-item answers: pristine creates of a taken subject and of fresh ones share the queue;
# each append gets its own answer, never its batch neighbour's
from shared.events import DomainEvent
store.append("race/taken", [DomainEvent("RaceProbed", {"n": -1})], [store.is_subject_pristine("race/taken")])
lost = {}
def twin(i):
    subject = "race/taken" if i % 2 == 0 else f"race/fresh-{i}"
    try:
        store.append(subject, [DomainEvent("RaceProbed", {"n": i})], [store.is_subject_pristine(subject)])
        lost[i] = "ok"
    except Exception as error:
        lost[i] = type(error).__name__
pair = [threading.Thread(target=twin, args=(i,)) for i in range(16)]
for t in pair: t.start()
for t in pair: t.join()
print(json.dumps({"results": results, "stats": stats, "lost": lost}))
'''


@pytest.fixture(scope="module")
def result(tmp_path_factory) -> dict:
    app = write(tmp_path_factory.mktemp("appendbatch"), files(DjangoEventSourcingAdapter, "library"))
    done = run_driver(app, DRIVER, {**store_env(DjangoEventSourcingAdapter), "APP_ROLE": "api"})
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_concurrent_appends_share_commits(result):
    # 30 appends through one queue with one batch in flight: fewer flushes than appends
    assert set(result["results"].values()) == {"ok"}, result["results"]
    stats = result["stats"]
    assert stats["appends"] >= 30, stats
    assert stats["flushes"] < stats["appends"], stats


def test_every_append_keeps_its_own_answer(result):
    # the eight creates of the taken subject lose, the eight fresh ones commit
    assert {int(i): v for i, v in result["lost"].items()} == {
        i: "PreconditionFailed" if i % 2 == 0 else "ok" for i in range(16)}, result["lost"]


def test_the_batch_bound_holds(result):
    stats = result["stats"]
    assert stats["largest"] <= 32, stats
