"""The schedule of the fault tests (blueprint/vectors/README.md, "The fault tests"), drawn from a seed."""

from __future__ import annotations

from typing import Any

EVENTS = ["opened", "opened-due", "renewed", "renewed-due", "renewed-due", "held", "reminded", "overdue", "overdue", "returned"]
FAULTS = ["none", "again", "older", "rival", "kill", "lost-send", "lost-answer", "halt"]


def schedule(seed: int) -> list[dict[str, Any]]:
    x = seed

    def pick(n: int) -> int:
        nonlocal x
        x = x * 48271 % 2147483647
        return x % n

    for _ in range(10):
        pick(1)
    steps = []
    for at in range(1, 17):
        step: dict[str, Any] = {"instance": ["i1", "i2"][pick(2)], "event": EVENTS[pick(10)], "fault": FAULTS[pick(8)], "at": at}
        k = pick(10)
        if step["fault"] == "kill":
            step["after"] = k % 5
        if step["fault"] == "halt":
            step["repair"] = "retry" if k % 2 == 0 else "skip"
        steps.append(step)
    return steps


def feed_event(events: dict, name: str, instance: str, at: int) -> dict[str, Any]:
    """The event `at` n as `pm-sequence` and `pm-schedule` build it from their data."""
    return {"id": str(at), "position": at, "type": events[name]["type"], "time": f"2026-01-01T00:00:{at:02}.000Z",
            "data": {"id": instance, **events[name]["data"]}}


# runs a schedule without its faults through the pure steps of a generated app
PURE_RUN = """
from shared.process_manager import iso, on_event, on_timer, stored
from process_managers import DEFINITIONS

def pure_run(definition, steps, now):
    records, sent, skipped = {}, [], []
    for step, event in steps:
        record = records.get(step["instance"])
        first = on_event(definition, record, event)
        record = record if first is None else first.record
        while record is not None:
            if record["outbox"]:
                command, *rest = record["outbox"]
                if step.get("repair") == "skip":
                    skipped.append(command["id"])
                else:
                    sent.append(command)
                record = {**record, "outbox": rest}
                continue
            due = next(((n, t) for n, t in record["timers"].items() if t["due"] <= now), None)
            if due is None:
                break
            record = on_timer(definition, record, due[0], due[1]["armingId"]).record
        if record is not None:
            records[step["instance"]] = record
    return {"steps": [s for s, _ in steps], "sent": sent, "skipped": skipped,
            "records": [records[i] for i in ("i1", "i2") if i in records]}
"""
