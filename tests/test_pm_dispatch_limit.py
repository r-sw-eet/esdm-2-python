"""At most 8 process instances send their outbox at once across every process manager of a
worker (nimbus MAX_DISPATCHES): a burst of due instances must not flood the write side. Runs
pm_engine.dispatch on the dispatch pool the generated worker module declares."""

from __future__ import annotations

import ast
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from esdm2python.runtime import process_manager as pm_engine
from esdm2python.runtime import subscriptions as rule
from support import ADAPTERS, files
from test_outbox_halt import Clock, _store


def _pool(adapter):
    source = files(adapter, "library")["shared/workers.py"]
    nodes = [n for n in ast.parse(source).body if isinstance(n, ast.Assign)
             and {getattr(t, "id", "") for t in n.targets} & {"MAX_DISPATCHES", "_SENDING"}]
    scope: dict = {"ThreadPoolExecutor": ThreadPoolExecutor}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "workers", "exec"), scope)
    return scope["_SENDING"]


@pytest.mark.parametrize("adapter", ADAPTERS, ids=["python", "python-esdb"])
def test_at_most_eight_instances_send_at_once_across_the_process_managers(adapter):
    # catches a dispatch pool sized apart from the family (16 sends at once where nimbus has 8)
    pool = _pool(adapter)
    stores = []
    for manager in ("loan-watch", "fee-watch"):
        store = None
        for n in range(12):
            store = _store("charge-fine", key=f"{manager}-{n}", store=store)
        stores.append(({"name": manager}, store))
    lock, gate = threading.Lock(), threading.Event()
    state = {"now": 0, "most": 0}

    def send(entry):
        with lock:
            state["now"] += 1
            state["most"] = max(state["most"], state["now"])
        gate.wait(0.3)
        with lock:
            state["now"] -= 1
        return "accepted"

    rounds = [threading.Thread(target=pm_engine.dispatch, args=(definition, store, send),
                               kwargs={"clock": Clock(), "pool": pool, "transient": rule.is_transient})
              for definition, store in stores]
    for thread in rounds:
        thread.start()
    for thread in rounds:
        thread.join(10)
    pool.shutdown()
    assert state["most"] == 8
