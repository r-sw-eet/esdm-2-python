"""Blueprint section 0 kinds, same names and values as nimbus: the choices are closed enums whose
values are the family's strings (so stored documents and JSON answers stay the same), and the
store's failure carries its FailureKind."""

from __future__ import annotations

import datetime as dt

import pytest

from support import ADAPTERS, files

NOW = dt.datetime(2026, 1, 31, 12, tzinfo=dt.timezone.utc)


def _module(source: str, name: str):
    import types

    module = types.ModuleType(name)
    exec(compile(source, name, "exec"), module.__dict__)
    return module


def test_the_query_refusal_is_named_as_the_family_names_it():
    from esdm2python.runtime import query

    assert issubclass(query.QueryRefusal, Exception) and not hasattr(query, "Refused")


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_role_and_the_store_failure_kinds(adapter):
    emitted = files(adapter, "todo")
    assert "class Role(StrEnum):" in emitted["shared/app.py"] and "ROLES = tuple(Role)" in emitted["shared/app.py"]
    store = emitted["shared/store.py"]
    assert "class FailureKind(StrEnum):" in store and "class StoreFailure(RuntimeError):" in store
    for kind in ("unreachable", "misconfigured", "conflict", "refused"):
        assert f'= "{kind}"' in store
    assert "StoreError" not in store


def _fields(kind) -> list[str]:
    import dataclasses

    assert dataclasses.is_dataclass(kind) and kind.__dataclass_params__.frozen, kind
    return [f.name for f in dataclasses.fields(kind)]


def test_misconfigured_is_an_error_type_the_rule_reads():
    from esdm2python.runtime import subscriptions as rule

    assert issubclass(rule.Misconfigured, Exception)
    assert rule.configuration(rule.Misconfigured("MONGO_URL must be set"))
    assert rule.classify(rule.Misconfigured("x")) is not rule.Kind.TRANSIENT


def test_the_ports_are_protocols():
    from typing import Protocol

    from esdm2python.runtime import subscriptions as rule

    assert issubclass(rule.Subscription, Protocol) and {"id", "types", "key", "handle"} <= set(
        rule.Subscription.__annotations__) | set(dir(rule.Subscription))


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_store_event_and_the_preconditions_are_named_as_nimbus_names_them(adapter):
    emitted = files(adapter, "todo")
    events = emitted["shared/events.py"]
    assert "class StoreEvent:" in events and "class Event:" not in events
    for field in ("id: str", "source: str", "subject: str", "type: str", "time: str", "position: int",
                  "causation_id: str | None", "hash: str | None"):
        assert f"    {field}" in events, field
    store = emitted["shared/store.py"]
    assert "class Precondition:" in store and "_Precondition" not in store
    names = ["is_subject_pristine", "is_subject_populated",
             "is_subject_on_event_id" if adapter.__name__.endswith("DbAdapter") else "is_subject_on_playhead"]
    assert all(f"def {name}(" in store for name in names)


def test_the_window_ticket_and_the_step_outcome_are_records():
    # catches the window's ticket kept as a mutable [position, done] list and the outcome of a
    # step as a bare tuple (blueprint section 1: Ticket and Outcome)
    import dataclasses

    from esdm2python.runtime import keyed
    from esdm2python.runtime import subscriptions as rule

    window = keyed.Window()
    first, second = window.admit(4, "a", 10), window.admit(7, "b", 20)
    assert dataclasses.is_dataclass(first) and (first.position, first.hash, first.bytes) == (4, "a", 10)
    with pytest.raises(dataclasses.FrozenInstanceError):
        first.position = 5
    assert window.done(second) is None and window.done(first) == 7
    assert [f.name for f in dataclasses.fields(rule.Outcome)] == ["done", "value", "troubled", "past"]
    assert rule.Outcome(False) == rule.Outcome(False, None, False)
