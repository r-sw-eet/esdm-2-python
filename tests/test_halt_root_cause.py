"""A halt's stored error names the root cause under any wrapper: an operator must see whether a
lost race or a refused command stopped the subscription."""

from __future__ import annotations

from esdm2python.runtime import subscriptions as rule
from test_status_oldest_event import _Statuses


class SchemaConflict(Exception):
    pass


class HandlerFailed(RuntimeError):
    pass


def test_the_stored_halt_names_the_wrapped_schema_conflict():
    # catches a halt error that names only the outer wrapper
    statuses = _Statuses()
    registry = rule.Registry(statuses, sleep=lambda _wait: None)
    registry.register("x_1")

    def handle():
        try:
            raise SchemaConflict("409 schema conflict: amount must be an integer")
        except SchemaConflict as inner:
            raise HandlerFailed("projection step failed") from inner

    assert registry.handle_or_halt("x_1", "5", "a", handle) is False
    error = statuses.get("x_1")["error"]
    assert "HandlerFailed: projection step failed" in error and "SchemaConflict: 409 schema conflict" in error
    assert rule.health(["x_1"], statuses.rows(), {})["haltedSubscriptions"][0]["error"] == error


def test_an_error_raised_while_another_was_handled_names_both():
    try:
        try:
            raise KeyError("x")
        except KeyError:
            raise ValueError("bad row") from None
    except ValueError as plain:
        assert rule.describe(plain) == "ValueError: bad row"
    try:
        try:
            raise KeyError("x")
        except KeyError:
            raise ValueError("bad row")
    except ValueError as chained:
        assert rule.describe(chained) == "ValueError: bad row; caused by KeyError: 'x'"
