"""A subscription whose keyed lanes fail at once shows the oldest failing event, the one that holds
its cursor back, whichever lane reported last; a later event that passes never hides it, and a
halt is never replaced by another lane's report."""

from __future__ import annotations

import threading

from esdm2python.runtime import subscriptions as rule


class _Statuses:
    """The status port: whole statuses (the old registry) or fields of one row."""

    def __init__(self) -> None:
        self.rows_by_id: dict[str, dict] = {}

    def get(self, sid: str) -> dict | None:
        return self.rows_by_id.get(sid)

    def put(self, *args) -> None:
        if len(args) == 1:
            self.rows_by_id[args[0]["id"]] = dict(args[0])
            return
        sid, fields, unset = args
        row = self.rows_by_id.setdefault(sid, {"id": sid})
        for name, value in fields.items():  # dotted names reach into a sub-document, as in Mongo
            *path, last = name.split(".")
            self._at(row, path)[last] = value
        for name in unset:
            *path, last = name.split(".")
            self._at(row, path).pop(last, None)

    def repair(self, sid: str, event_id, fields: dict, position: int | None = None) -> bool:
        row = self.rows_by_id.get(sid)
        if row is None or row.get("state") != "halted" or row.get("event_id") != event_id:
            return False
        self.put(sid, fields, ["failures"])
        if position is not None:
            row["position"] = max(row.get("position") or 0, position)
        return True

    @staticmethod
    def _at(row: dict, path: list[str]) -> dict:
        for part in path:
            row = row.setdefault(part, {})
        return row

    def rows(self) -> list[dict]:
        return list(self.rows_by_id.values())

    def move(self, sid: str, position: int) -> None:
        pass


class _Bug(Exception):
    pass


def _shown(statuses: _Statuses) -> tuple[str, str]:
    row = statuses.get("x_1")
    return row["state"], str(row.get("event_id") or row.get("eventId"))


def test_the_oldest_failing_lane_is_shown_and_a_later_pass_does_not_hide_it():
    # catches a status that names the lane which reported last (the later event 9), not event 5
    statuses = _Statuses()
    registry = rule.Registry(statuses, sleep=lambda _wait: None)
    registry.register("x_1")
    late_failed, early_failed, checked = threading.Event(), threading.Event(), threading.Event()
    seen: dict[str, tuple[str, str]] = {}

    def late():
        if not late_failed.is_set():
            late_failed.set()
            raise _Bug("late lane")
        early_failed.wait(5)
        seen["both failing"] = _shown(statuses)

    def early():
        if not early_failed.is_set():
            late_failed.wait(5)
            early_failed.set()
            raise _Bug("early lane")
        checked.wait(5)

    lanes = [threading.Thread(target=registry.handle_or_halt, args=("x_1", "9", "b", late)),
             threading.Thread(target=registry.handle_or_halt, args=("x_1", "5", "a", early))]
    for lane in lanes:
        lane.start()
    lanes[0].join(5)
    seen["after the later passed"] = _shown(statuses)
    checked.set()
    lanes[1].join(5)

    assert seen["both failing"] == ("retrying", "5")
    assert seen["after the later passed"] == ("retrying", "5")
    assert _shown(statuses)[0] == "running"


def test_a_halt_stays_shown_while_another_lane_retries_and_passes():
    # catches a halt that a later retry or pass of another lane overwrites in the status
    statuses = _Statuses()
    registry = rule.Registry(statuses, sleep=lambda _wait: None)
    registry.register("x_1")

    def broken():
        raise _Bug("poison")

    assert registry.handle_or_halt("x_1", "5", "a", broken) is False
    tries = iter([_Bug("once")])

    def flaky():
        error = next(tries, None)
        if error is not None:
            raise error

    registry.handle_or_halt("x_1", "9", "b", flaky)
    assert _shown(statuses) == ("halted", "5")


def test_of_two_halted_lanes_the_older_event_stays_shown():
    # catches a later halt (event 9) that replaces the older one (event 5) holding the cursor back
    statuses = _Statuses()
    registry = rule.Registry(statuses, sleep=lambda _wait: None)
    registry.register("x_1")

    def broken():
        raise _Bug("poison")

    registry.handle_or_halt("x_1", "9", "b", broken)
    registry.handle_or_halt("x_1", "5", "a", broken)
    assert _shown(statuses) == ("halted", "5")


def test_a_passing_lane_key_keeps_the_count_of_the_events_handling():
    # catches a step before the handler (the lane key) that clears the stored count when it
    # passes: one failure stored, one of the key, then the handler fails: the third halts
    statuses = _Statuses()
    statuses.rows_by_id["x_1"] = {"id": "x_1", "state": "running", "failures": {"7": 1}}
    registry = rule.Registry(statuses, sleep=lambda _wait: None)
    tries = iter([_Bug("key once")])

    def key():
        error = next(tries, None)
        if error is not None:
            raise error
        return "lane"

    found = registry.value_or_halt("x_1", "7", "a", key).done
    assert found is True
    crashes = iter([_Bug("crash")])

    def handle():
        error = next(crashes, None)
        if error is not None:
            raise error

    assert registry.handle_or_halt("x_1", "7", "a", handle) is False
    assert _shown(statuses) == ("halted", "7")
