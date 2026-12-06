"""Blueprint section 0 kinds, same names and values as nimbus: the choices are closed enums whose
values are the family's strings (so stored documents and JSON answers stay the same), and the
store's failure carries its FailureKind."""

from __future__ import annotations

import datetime as dt
from enum import StrEnum
from pathlib import Path

import pytest

from support import ADAPTERS, files

NOW = dt.datetime(2026, 1, 31, 12, tzinfo=dt.timezone.utc)


def _module(source: str, name: str):
    import types

    module = types.ModuleType(name)
    exec(compile(source, name, "exec"), module.__dict__)
    return module


def test_the_failure_rule_choices():
    from esdm2python.runtime import subscriptions as rule

    assert issubclass(rule.Kind, StrEnum) and [k.value for k in rule.Kind] == ["transient", "refusal", "fatal"]
    assert [s.value for s in rule.SubscriptionState] == ["running", "retrying", "halted"]
    assert rule.classify(RuntimeError("x")) is rule.Kind.FATAL
    assert rule.TRANSIENT == "transient" and rule.HALTED == "halted"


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


def test_the_records_of_the_registry_and_the_process_engine():
    # catches statuses, refs and halts kept as loose dicts with no named kind behind them
    from esdm2python.runtime import process_manager as pm
    from esdm2python.runtime import subscriptions as rule

    assert _fields(rule.EventRef) == ["id", "type"]
    assert _fields(rule.SubscriptionStatus) == ["id", "state", "event", "error", "attempts", "since"]
    assert _fields(rule.HaltedProcess) == ["id", "instance", "command", "event", "error", "attempts", "since"]
    assert _fields(pm.InstanceDoc) == list(pm.FIELDS)
    status = rule.SubscriptionStatus("a_1", rule.HALTED, rule.EventRef("7", "x"), "E", 3, "2026-01-01T00:00:00Z")
    assert status.json() == {"id": "a_1", "state": "halted", "event": {"id": "7", "type": "x"}, "error": "E",
                             "attempts": 3, "since": "2026-01-01T00:00:00Z"}
    assert rule.statuses(["a_1"], [{"id": "a_1", "state": "running"}])[0] == rule.SubscriptionStatus(
        "a_1", rule.RUNNING, None, None, 0, None)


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
    for field in ("id: str", "source: str", "subject: str", "type: str", "time: dt.datetime", "position: int",
                  "causation_id: str | None", "hash: str | None"):
        assert f"    {field}" in events, field
    store = emitted["shared/store.py"]
    assert "class Precondition:" in store and "_Precondition" not in store
    names = ["is_subject_pristine", "is_subject_populated",
             "is_subject_on_event_id" if adapter.__name__.endswith("DbAdapter") else "is_subject_on_playhead"]
    assert all(f"def {name}(" in store for name in names)
    rows = emitted["shared/mongo.py"]
    assert "class RowReader(Protocol):" in rows and "class RowWriter(Protocol):" in rows


def test_the_window_ticket_and_the_step_outcome_are_records():
    # catches the window's ticket kept as a mutable [position, done] list and the outcome of a
    # step as a bare tuple (blueprint section 1: Ticket and Outcome)
    import dataclasses

    from esdm2python.runtime import keyed
    from esdm2python.runtime import subscriptions as rule

    window = keyed.Window()
    first, second = window.admit(4, "a"), window.admit(7, "b")
    assert dataclasses.is_dataclass(first) and (first.position, first.key) == (4, "a")
    with pytest.raises(dataclasses.FrozenInstanceError):
        first.position = 5
    assert window.done(second) is None and window.done(first) == 7
    assert [f.name for f in dataclasses.fields(rule.Outcome)] == ["done", "value", "troubled"]
    assert rule.Outcome(False) == rule.Outcome(False, None, False)


def test_the_pm_definition_and_step_are_records():
    # catches the process manager definition kept as a loose dict and the step mutating the
    # instance record in place (blueprint section 1: Definition and Step are Records)
    import dataclasses

    from esdm2python import process_managers as p0006
    from esdm2python.model import create_model, load_directory
    from esdm2python.runtime import process_manager as pm

    assert _fields(pm.Definition) == ["name", "correlation", "defaults", "starts", "feed", "timers",
                                      "on_event", "on_timer", "ends"]
    reaction = pm.Reaction(None, {"outcome": lambda state, event, now=None, today=None: "x"}, (), (),
                            (), {}, {})
    definition = pm.Definition("trial-expiry", "id", {"id": None, "outcome": None}, ["trial-started"],
                               ["trial-started"], {"trial-end": {"value": 3, "unit": "seconds"}},
                               {"trial-started": reaction}, {},
                               [lambda state, now=None, today=None: False])
    record = pm.new_record(definition, "A")
    before = {**record, "state": dict(record["state"]), "timers": dict(record["timers"]),
              "outbox": list(record["outbox"])}
    event = {"id": "1", "position": 1, "name": "trial-started", "data": {"id": "A"}, "time": NOW}
    step = pm.step(definition, record, definition.reaction("trial-started"), event["data"], "1", NOW)
    assert dataclasses.is_dataclass(step) and step.__dataclass_params__.frozen
    assert [f.name for f in dataclasses.fields(pm.Step)] == ["record", "commands"]
    assert step.record is not record and step.record["state"]["outcome"] == "x"
    assert record == before, "the step mutated the record it was given"
    model = create_model(load_directory(Path(__file__).resolve().parent.parent / "examples" / "trials" / "model"))
    source = p0006.definitions_source(model)
    assert "Definition(" in source and '"name":' not in source.split("DEFINITIONS = [", 1)[1]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_feed_yields_feed_items(adapter):
    # catches a feed that yields bare events and None (blueprint FeedItem: connected / {position, event})
    emitted = files(adapter, "library")
    scope: dict = {}
    exec(compile(emitted["shared/events.py"].split("\n# event type ->")[0], "events.py", "exec"), scope)
    fed = scope["Fed"](3, None)
    assert (fed.position, fed.event) == (3, None) and isinstance(scope["CONNECTED"], scope["Connected"])
    assert "yield Fed(" in emitted["shared/store.py"] and "yield CONNECTED" in emitted["shared/store.py"]
    assert "yield None" not in emitted["shared/store.py"]
