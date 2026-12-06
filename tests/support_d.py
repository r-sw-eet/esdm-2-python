"""Helpers of the read-side tests: the emitted query runtime and finder specs in process, the
emitted read store (`shared/mongo.py`) over a real or fake collection, and a worker of an
emitted app run as a process."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

from support import files as generated

# a driver's way to build a stored event the folds read (`shared.events.StoreEvent`)
EVENT = r'''
import datetime as _dt
from shared.events import StoreEvent as _Event

def event(position, kind, data, subject="/x"):
    return _Event(id=str(position), position=position, type=kind, subject=subject, data=data,
                  time=_dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc))
'''


def files(adapter, name: str) -> dict[str, str]:
    return generated(adapter, name)


def runtime(emitted: dict[str, str]):
    module = types.ModuleType("query_runtime")
    exec(compile(emitted["shared/query.py"], "shared/query.py", "exec"), module.__dict__)
    return module


def specs(emitted: dict[str, str], finders: str) -> dict:
    source = "\n".join(line for line in emitted[finders].splitlines() if not line.startswith(("from ", "import ")))
    scope: dict = {}
    exec(compile(source, finders, "exec"), scope)
    return {k: v for k, v in scope.items() if k.startswith("SPEC_")}


def q(**params) -> dict[str, list[str]]:
    return {k: v if isinstance(v, list) else [str(v)] for k, v in params.items()}


def mongo_module(emitted: dict[str, str]) -> dict:
    """`shared/mongo.py` executed in process, its module-level imports resolved to the emitted
    query runtime (a method that imports at call time needs the app on the path)."""
    query = runtime(emitted)
    shared = types.ModuleType("shared")
    shared.query = query
    saved = {name: sys.modules.get(name) for name in ("shared", "shared.query")}
    sys.modules.update({"shared": shared, "shared.query": query})
    try:
        scope: dict = {"__name__": "shared.mongo"}
        exec(compile(emitted["shared/mongo.py"], "shared/mongo.py", "exec"), scope)
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
    return scope


def start_worker(app: Path, env: dict[str, str], log: Path) -> subprocess.Popen:
    """The emitted app's worker as one process in a session of its own, so `stop` ends it whole."""
    with open(log, "a") as out:
        return subprocess.Popen([sys.executable, "manage.py", "worker"], cwd=app, stdout=out, stderr=subprocess.STDOUT,
                                env={**os.environ, "DJANGO_SETTINGS_MODULE": "config.settings", "APP_ROLE": "worker",
                                     "WORKER_PROCESSES": "1", **env}, start_new_session=True)


def stop(worker: subprocess.Popen) -> None:
    try:
        os.killpg(worker.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    worker.wait(timeout=30)


def until(check, timeout: float = 60.0, every: float = 0.3):
    """The first truthy answer of `check`, or its last answer once `timeout` passed."""
    deadline = time.time() + timeout
    while True:
        found = check()
        if found or time.time() > deadline:
            return found
        time.sleep(every)
