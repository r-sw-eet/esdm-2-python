"""A worker whose feed task ends (an error nobody expected, or a return) stops its heartbeat at
once and ends with exit 1, so compose restarts it; `ops status --alive` must not read a fresh
beat from a worker that no longer runs its feeds. Drives the generated worker command."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from support import ADAPTERS, files, write

_DRIVER = """
import asyncio, os, sys
sys.path.insert(0, sys.argv[1])
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django
django.setup()
from shared.management.commands import worker
worker.HEARTBEAT_EVERY_MS = 100
async def ends(subscription):
    await asyncio.sleep(0.5)
    if sys.argv[2] == "raise":
        raise RuntimeError("a feed bug")
async def forever(subscription):
    await asyncio.Event().wait()
class Sub:
    def __init__(self, sid, run):
        self.id, self.run = sid, run
async def run(subscription):
    await subscription.run(subscription)
worker.feed.run = run
asyncio.run(worker._run([Sub("a_1", ends), Sub("b_1", forever)], [], beat=sys.argv[3] == "beat"))
print("still running")
"""


@pytest.mark.parametrize("how", [("raise", "beat"), ("return", "nobeat")], ids=["raises", "returns"])
def test_a_feed_task_that_ends_stops_the_beat_and_exits_1(tmp_path, how):
    # catches a worker that only logs a dead feed and goes on beating (never restarted), one that
    # waits for every task when one returned without an error, or a beat file left fresh on exit
    app = write(tmp_path, files(ADAPTERS[1], "library"))
    beat = tmp_path / "alive"
    beat.write_text("an earlier beat")
    driver = tmp_path / "dead_feed.py"
    driver.write_text(_DRIVER)
    env = {**os.environ, "OPS_HEARTBEAT": str(beat), "MONGO_URL": "mongodb://127.0.0.1:1", "MONGO_DB": "dead",
           "ESDB_URL": "http://127.0.0.1:1"}
    try:
        done = subprocess.run([sys.executable, str(driver), str(app), *how], env=env, capture_output=True,
                              text=True, timeout=20)
    except subprocess.TimeoutExpired:
        pytest.fail("the worker went on after its feed task ended")
    assert done.returncode == 1, done.stdout[-1000:] + done.stderr[-1000:]
    assert not beat.exists(), "the beat outlived the worker"
