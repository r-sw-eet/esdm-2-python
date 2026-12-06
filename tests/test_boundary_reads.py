"""A boundary write (0007) reads only the events its instances consult. Before, it read and
decoded every stored event while it held the append lock: 250 ms per register-reader on a
10,000-event library store, and every other write of the app queued behind it. The criteria
become a store-neutral narrowing tree (`shared/boundaries.py`) that the PostgreSQL store turns
into SQL over the payload and the EventSourcingDB store into an EventQL selector."""

from __future__ import annotations

import ast
import types

from esdm2python.adapters.django import DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter
from support import files


class _Jsonb:
    """The driver's JSON parameter, compared by the document it wraps."""

    def __init__(self, obj) -> None:
        self.obj = obj

    def __eq__(self, other) -> bool:
        return isinstance(other, _Jsonb) and other.obj == self.obj

    def __repr__(self) -> str:
        return f"Jsonb({self.obj!r})"


def _function(source: str, name: str):
    """One top-level function of an emitted module, run without the module's imports."""
    node = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == name)
    scope: dict = {"Jsonb": _Jsonb}
    exec(compile(ast.Module(body=[node], type_ignores=[]), name, "exec"), scope)
    return scope[name]


def _narrowed():
    return _function(files(DjangoEventSourcingAdapter, "library")["shared/store.py"], "_narrowed")


def _boundaries(adapter):
    module = types.ModuleType("boundaries")
    source = "\n".join(line for line in files(adapter, "library")["shared/boundaries.py"].splitlines()
                       if not line.startswith("from shared."))
    exec(compile(source, "shared/boundaries.py", "exec"), module.__dict__)
    return {b["name"]: b for b in module.BOUNDARIES}, module


def test_every_consult_carries_its_narrowing_tree():
    # catches a consult without a narrowing: the store would read every event of its type
    by_name, _ = _boundaries(DjangoEventSourcingAdapter)
    consults = by_name["one-card-per-email"]["consults"]
    for name in ("reader-registered", "account-closed"):
        assert consults[name]["narrow"] == {"t": "eq", "field": "email", "key": "email"}
    assert by_name["at-most-two-renewals"]["consults"]["loan-renewed"]["narrow"] == {"t": "eq", "field": "id", "key": "loan"}


def test_the_postgres_check_reads_only_consulted_types_and_keys():
    # catches a history read of every stored event (all types, all instances); containment, so
    # the payload's GIN index serves the key
    store = files(DjangoEventSourcingAdapter, "library")["shared/store.py"]
    narrowed = _narrowed()
    by_name, _ = _boundaries(DjangoEventSourcingAdapter)
    for consult in by_name["one-card-per-email"]["consults"].values():
        assert narrowed(consult["narrow"], {"email": "a@b.de"}) == ("payload @> %s", [_Jsonb({"email": "a@b.de"})])
    assert "CREATE INDEX IF NOT EXISTS eventstore_type_id ON eventstore (type, id)" in store
    consulted = store[store.index("def _consulted"):store.index("def _narrowed")]
    assert "(type = %s AND {narrow})" in consulted


def test_a_key_it_cannot_compare_as_text_does_not_narrow():
    # catches a narrowing that drops rows the check must see (a number compared as a JSON string)
    narrowed = _narrowed()
    tree = {"t": "eq", "field": "id", "key": "loan"}
    assert narrowed(tree, {"loan": "0f8f"}) == ("payload @> %s", [_Jsonb({"id": "0f8f"})])
    assert narrowed(tree, {"loan": 7}) == ("TRUE", [])


def test_an_or_criteria_narrows_to_a_superset():
    # catches an OR criteria turned into AND: it would hide rows that match one side only
    from esdm2python import boundaries

    event = types.SimpleNamespace(data=types.SimpleNamespace(has=lambda name: name in ("email", "backup")))

    def eq(name, key):
        return {"t": "bin", "op": "=", "l": {"t": "path", "target": {"t": "id", "name": "event"}, "property": name},
                "r": {"t": "id", "name": key}}

    narrowed = _narrowed()
    tree = boundaries._narrow_tree({"t": "or", "l": eq("email", "email"), "r": eq("backup", "email")}, event)
    assert narrowed(tree, {"email": "x"}) == ("(payload @> %s OR payload @> %s)", [_Jsonb({"email": "x"}), _Jsonb({"backup": "x"})])
    # a comparison it cannot express matches every row, so the OR around it reads every row of the type
    loose = boundaries._narrow_tree({"t": "or", "l": eq("email", "email"), "r": {"t": "bin", "op": ">", "l": {}, "r": {}}}, event)
    assert narrowed(loose, {"email": "x"}) == ("(payload @> %s OR TRUE)", [_Jsonb({"email": "x"})])
    assert boundaries._narrow_tree(eq("nickname", "email"), event) == {"t": "any"}


def test_the_esdb_check_reads_only_the_instances_events():
    # catches an EventQL read of every event of the consulted types
    _, module = _boundaries(DjangoEventSourcingDbAdapter)
    boundary = next(b for b in module.BOUNDARIES if b["name"] == "one-card-per-email")
    selector = module.selector(boundary, {"email": "a@b.de"})
    assert selector.count("e.data.payload.email == 'a@b.de'") == 2
    assert "e.type == 'library.reader.reader-registered'" in selector
    assert "e.type == 'library.reader.account-closed'" in selector
