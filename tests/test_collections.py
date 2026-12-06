"""An array field stays a list from the command to the read model row: the state defaults it
to an empty list (never one shared list), and both the insert and the update of the row carry
the list itself, never its repr (once stored as "['rush']")."""

import datetime as dt

import pytest

from esdm2python.model import create_model
from support import ADAPTERS
from support_a import InProcess, MemoryStore, write_files

LABELS = {"type": "array", "items": {"type": "string"}}


def _model(state_field: str = "stage"):
    return create_model(_documents(state_field))


def _documents(state_field: str) -> list[dict]:
    return _renamed([
        {"kind": "domain", "name": "shop"},
        {"kind": "bounded-context", "name": "sales"},
        {
            "kind": "aggregate",
            "name": "order",
            "scope": {"boundedContext": "sales"},
            "identifiedBy": {"field": "id"},
            "state": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "labels": {**LABELS, "default": []},
                    "stage": {"type": "string", "default": "placed"},
                },
                "required": ["id", "labels"],
            },
        },
        {
            "kind": "command",
            "name": "place-order",
            "scope": {"boundedContext": "sales", "aggregate": "order"},
            "data": {"type": "object", "properties": {"labels": LABELS}, "required": ["labels"]},
            "publishes": ["order-placed"],
        },
        {
            "kind": "command",
            "name": "relabel-order",
            "scope": {"boundedContext": "sales", "aggregate": "order"},
            "data": {"type": "object", "properties": {"id": {"type": "string"}, "labels": LABELS}, "required": ["id", "labels"]},
            "publishes": ["order-relabeled"],
        },
        {
            "kind": "event",
            "name": "order-placed",
            "scope": {"boundedContext": "sales", "aggregate": "order"},
            "data": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "labels": LABELS, "stage": {"type": "string", "default": "placed"}},
                "required": ["id", "labels", "stage"],
            },
        },
        {
            "kind": "event",
            "name": "order-relabeled",
            "scope": {"boundedContext": "sales", "aggregate": "order"},
            "data": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "labels": LABELS},
                "required": ["id", "labels"],
            },
        },
        {
            "kind": "state-machine",
            "name": "order-lifecycle",
            "scope": {"boundedContext": "sales", "aggregate": "order"},
            "initial": "placed",
            "states": [{"name": "placed"}],
            "transitions": [{"on": "order-placed", "to": "placed"}, {"on": "order-relabeled", "to": "placed"}],
            "admits": [{"command": "relabel-order", "from": ["placed"]}],
        },
        {
            "kind": "read-model",
            "name": "orders",
            "scope": {"boundedContext": "sales"},
            "paradigm": "tabular",
            "schema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "labels": {**LABELS, "default": []},
                    "stage": {"type": "string"},
                },
                "required": ["id", "labels", "stage"],
            },
            "projections": [
                {"boundedContext": "sales", "aggregate": "order", "event": "order-placed", "rule": "Insert the row with its labels."},
                {"boundedContext": "sales", "aggregate": "order", "event": "order-relabeled", "rule": "Replace the labels."},
            ],
        },
    ], state_field)


def _renamed(documents: list[dict], state_field: str) -> list[dict]:
    import json

    return json.loads(json.dumps(documents).replace('"stage"', json.dumps(state_field)))


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_state_field_named_status_does_not_collide_with_the_state_machine(adapter):
    # catches `status=` emitted twice in one replace() and one dataclass: a SyntaxError
    files = adapter().generate(_model("status"), {"appName": "sales"}).files()
    for path, text in files.items():
        if path.endswith(".py"):
            compile(text, path, "exec")


@pytest.fixture(params=ADAPTERS, ids=["python", "python-esdb"])
def sales(tmp_path, request):
    store = MemoryStore()
    files = request.param().generate(_model(), {"appName": "sales"}).files()
    with InProcess(write_files(tmp_path / "app", files), store) as app:
        yield app, store


def test_the_state_defaults_the_collection_to_an_empty_list_of_its_own(sales):
    app, _ = sales
    order = app.module("sales.aggregates.order")
    first, second = order.OrderState(id="a"), order.OrderState(id="b")
    assert first.labels == [] and first.labels is not second.labels


def test_the_command_writes_the_list_into_its_event(sales):
    app, store = sales
    service = app.module("shared.runtime").get_app()
    order_id = service.run_place_order(["rush"])
    service.run_relabel_order(order_id, ["rush", "gift"])
    assert [e.data["labels"] for _, events, _, _ in store.appends for e in events] == [["rush"], ["rush", "gift"]]


def test_both_projection_paths_carry_the_list(sales, monkeypatch):
    app, _ = sales
    projections, events = app.module("sales.projections"), app.module("shared.events")
    domain = app.module("sales.domain")
    written = []
    monkeypatch.setattr(projections, "get_db", lambda: {"rm_orders": "rows"})
    monkeypatch.setattr(projections, "upsert", lambda rows, key, row, position, **kw: written.append((key, row, kw)))
    now = dt.datetime.now(dt.timezone.utc)
    projections.project_orders(events.StoreEvent("1", 1, domain.ORDER_PLACED, "/order/o", {"id": "o", "labels": ["rush"], "stage": "placed"}, now))
    projections.project_orders(events.StoreEvent("2", 2, domain.ORDER_RELABELED, "/order/o", {"id": "o", "labels": ["gift"]}, now))
    assert [(key, row["labels"], kw) for key, row, kw in written] == [
        ({"id": "o"}, ["rush"], {}), ({"id": "o"}, ["gift"], {"create": False})]
