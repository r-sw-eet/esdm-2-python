"""The C4 runner fails a polled step whose rows never come and checkpoints that never settle,
instead of going on: a drafted quote missing after its poll made every later step act on the
wrong quote, and the run then reported a list total of 1 against 2 far from its cause."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def c4(monkeypatch):
    pytest.importorskip("yaml")
    spec = importlib.util.spec_from_file_location("conformance_c4", ROOT / "scripts/conformance_c4.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    clock = {"now": 0.0}
    monkeypatch.setattr(module.time, "time", lambda: clock["now"])
    monkeypatch.setattr(module.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + s))
    monkeypatch.setattr(module, "log", lambda message: None)
    return module


STEPS = [
    {"name": "submit", "post": "intake/submit", "body": {}},
    {"name": "quote-drafted", "get": "quoting/list", "poll": True, "min_rows": 2, "poll_timeout": 5},
    {"name": "price", "post": "quoting/price", "body": {}},
]


def test_a_poll_that_times_out_is_reported(c4, monkeypatch):
    calls = []

    def http(port, method, path, body=None, headers=None):
        calls.append((method, path))
        return 200, {"items": [{"id": "q1"}]} if method == "GET" else {"id": "x"}

    monkeypatch.setattr(c4, "http", http)
    _, _, stalled = c4.run_steps(1, STEPS)
    assert stalled == ["quote-drafted"]
    assert sum(1 for m, _ in calls if m == "GET") >= 5  # it did poll for the whole timeout


def test_a_poll_that_sees_its_rows_is_not_reported(c4, monkeypatch):
    reads = {"n": 0}

    def http(port, method, path, body=None, headers=None):
        if method == "GET":
            reads["n"] += 1
            return 200, {"items": [{"id": "q1"}, {"id": "q2"}][: 1 + (reads["n"] > 2)]}
        return 200, {"id": "x"}

    monkeypatch.setattr(c4, "http", http)
    _, captures, stalled = c4.run_steps(1, STEPS)
    assert stalled == []


def test_checkpoints_that_never_settle_are_reported(c4, monkeypatch):
    reads = {"n": 0}

    def http(port, method, path, body=None, headers=None):
        reads["n"] += 1
        return 200, {"items": [], "total": reads["n"]}

    monkeypatch.setattr(c4, "http", http)
    assert c4.converge(1, [{"name": "list", "get": "quoting/list"}], {}) is None
