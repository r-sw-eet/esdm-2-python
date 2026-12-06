"""Reading a thrown value is itself guarded (blueprint R6-6): an error whose text, kind or cause
cannot be read is a fatal failure with a fixed text, and the count and the halt still happen,
in the subscription rule, a process step and an outbox send."""

from __future__ import annotations

import dataclasses

import support_b
from esdm2python.runtime import process_manager as pm
from esdm2python.runtime import subscriptions as rule
from support_c import MemStore
from test_outbox_halt import Clock, _store

UNREADABLE = "unreadable error"


class Unreadable(Exception):
    """Every read of it throws: its text, its repr and the attributes the rule looks at."""

    def __str__(self) -> str:
        raise ValueError("no text")

    def __repr__(self) -> str:
        raise ValueError("no repr")

    def __getattr__(self, name: str):
        raise RuntimeError(f"no {name}")


def test_r6_6_the_text_and_kind_of_an_unreadable_error_are_fixed():
    # catches a describe or classify that lets the inspection's own error escape
    assert rule.classify(Unreadable()) == rule.FATAL and rule.UNREADABLE_ERROR == UNREADABLE
    assert rule.describe(Unreadable()) == UNREADABLE
    assert rule.error_text(Unreadable()) == UNREADABLE


def test_r6_6_a_subscription_handler_that_throws_an_unreadable_error_halts_after_three():
    # catches a failure rule whose count or halt record raises on the error's text
    registry, _ = support_b.registry(rule)

    def handle() -> None:
        raise Unreadable()

    assert registry.handle_or_halt("pm_x_1", "7", "opened", handle) is False
    assert support_b.shown(registry.statuses, "pm_x_1") == ("halted", "7")
    assert registry.statuses.data["pm_x_1"]["error"] == UNREADABLE


DEFINITION = pm.Definition(
    "loan", "id", {"id": None, "outcome": None}, ["opened"], ["opened"], {},
    {"opened": pm.Reaction(set={"outcome": lambda state, data, **_: "x"})}, {}, [])


def test_r6_6_a_step_that_throws_an_unreadable_error_halts_the_instance_after_three():
    # catches a step guard whose halt text raises, so the count is never stored
    def outcome(state, data, **_):
        raise Unreadable()

    failing = dataclasses.replace(DEFINITION, on_event={"opened": pm.Reaction(set={"outcome": outcome})})
    store = MemStore()
    event = {"id": "1", "position": 1, "name": "opened", "data": {"id": "A"}, "time": pm._parse("2026-01-01T00:00:00Z")}
    assert [pm.on_event(failing, store, event) for _ in range(3)] == [False, False, True]
    assert store.record("A")["halted"]["error"] == UNREADABLE


def test_r6_6_a_send_that_throws_an_unreadable_error_halts_the_instance_after_three():
    # catches a dispatch whose strike reason or log line raises on the error's text
    store, clock = _store("charge-fine"), Clock()
    sent: list[str] = []

    def send(entry):
        sent.append(entry["id"])
        raise Unreadable()

    for _ in range(4):
        pm.dispatch(DEFINITION, store, send, clock=clock, transient=rule.is_transient)
        clock.now += 60
    assert len(sent) == 3
    assert store.record("L1")["halted"]["error"] == f"charge-fine (L1:charge-fine) not sent: {UNREADABLE}"
