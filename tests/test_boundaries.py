"""Proposal 0007 on both targets: the emitted `shared/boundaries.py` and the application
service of the users example. Each test names the wrong implementation it catches."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from esdm2python import boundaries as b0007
from esdm2python.adapters.django.adapter import DjangoEventSourcingAdapter
from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from esdm2python.model import create_model, load_directory
from support_a import InProcess, MemoryStore, write_files

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "users" / "model"


@pytest.fixture(scope="module")
def model():
    return create_model(load_directory(EXAMPLE))


def _module(model):
    errors = types.ModuleType("shared.errors")

    class DomainViolation(Exception):
        def details(self):
            return {}

    errors.DomainViolation = DomainViolation
    exec(compile(b0007.ERRORS, "errors", "exec"), errors.__dict__)
    sys.modules["shared.errors"] = errors
    try:
        module = types.ModuleType("boundaries")
        exec(compile(b0007.module_source(model), "boundaries.py", "exec"), module.__dict__)
    finally:
        del sys.modules["shared.errors"]
    return module, errors


def test_model_validates(model):
    assert b0007.validate(model) == []


def test_second_user_with_the_same_email_is_refused(model):
    # catches an invariant evaluated over the new events only, which never sees the first user
    module, errors = _module(model)
    boundary = module.BOUNDARIES[0]
    first = [("registered", {"id": "u1", "email": "ada@example.org", "name": "Ada"})]
    keys = module.plan(first)[0][1]
    module.check("register-user", boundary, keys, [], first)
    second = [("registered", {"id": "u2", "email": "ada@example.org", "name": "Ada Two"})]
    with pytest.raises(errors.InvariantViolation) as refused:
        module.check("register-user", boundary, keys, first, second)
    assert refused.value.details() == {
        "errorCode": "INVARIANT_VIOLATION", "command": "register-user",
        "boundary": boundary["name"], "invariant": boundary["invariants"][0][0],
    }


def test_other_email_is_another_instance(model):
    # catches a boundary that locks the whole event type instead of one key's instance
    module, _ = _module(model)
    boundary = module.BOUNDARIES[0]
    ada = [("registered", {"id": "u1", "email": "ada@example.org", "name": "Ada"})]
    bob = [("registered", {"id": "u2", "email": "bob@example.org", "name": "Bob"})]
    keys = module.plan(bob)[0][1]
    assert keys == {next(iter(keys)): "bob@example.org"}
    module.check("register-user", boundary, keys, ada, bob)


def test_selector_quotes_and_refuses_unsafe_keys(model):
    # catches a key spliced into EventQL unquoted, which lets a value rewrite the query
    module, _ = _module(model)
    boundary = module.BOUNDARIES[0]
    key = next(iter(module.plan([("registered", {"id": "x", "email": "a@b.c", "name": "n"})])[0][1]))
    assert "'a@b.c'" in module.selector(boundary, {key: "a@b.c"})
    with pytest.raises(ValueError):
        module.selector(boundary, {key: "x' OR 1 == 1 OR '"})


def test_postgres_judges_the_instance_inside_the_append_on_narrowed_rows(model):
    # catches a guard that reads every row of the consulted types, or none at all
    pytest.importorskip("psycopg")
    files = DjangoEventSourcingAdapter().generate(model).files()
    store = files["shared/store.py"]
    assert "pg_advisory_xact_lock(%s)" in store.split("def _append(subject", 1)[1].split("\ndef ", 1)[0]
    from psycopg.types.json import Jsonb

    namespace: dict = {"Jsonb": Jsonb}
    source = store.split("def _narrowed(", 1)[1].split("\n\n\n", 1)[0]
    exec("def _narrowed(" + source, namespace)
    narrow = {"t": "or", "l": {"t": "eq", "field": "email", "key": "email"}, "r": {"t": "any"}}
    sql, params = namespace["_narrowed"](narrow, {"email": "ada@example.org"})
    assert (sql, [p.obj for p in params]) == ("(payload @> %s OR TRUE)", [{"email": "ada@example.org"}])
    assert namespace["_narrowed"]({"t": "eq", "field": "n", "key": "n"}, {"n": 3}) == ("TRUE", [])


def test_esdb_app_appends_with_a_bounded_precondition(model):
    # catches an unbounded precondition (it would refuse every later write)
    store = DjangoEventSourcingDbAdapter().generate(model).files()["shared/store.py"]
    assert "e.id AS INT > {position} AND {selector}" in store


@pytest.fixture(params=[DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter], ids=["python", "python-esdb"])
def users(model, tmp_path, request):
    store = MemoryStore()
    with InProcess(write_files(tmp_path / "app", request.param().generate(model).files()), store) as app:
        yield app, store


def test_in_memory_app_refuses_and_frees_after_removal(users):
    # catches a check that ignores the removal event, which would block re-registration forever
    app, _ = users
    service = app.module("shared.runtime").get_app()
    errors = app.module("shared.errors")
    ada = service.run_register_user("ada@example.org", "Ada")
    with pytest.raises(errors.InvariantViolation):
        service.run_register_user("ada@example.org", "Ada Two")
    service.run_register_user("bob@example.org", "Bob")
    service.run_remove_user(ada)
    service.run_register_user("ada@example.org", "Ada Again")


def test_a_boundary_that_keeps_moving_answers_concurrent_write(users, monkeypatch):
    # catches a lost boundary race answered as a broken invariant, or retried forever
    app, store = users
    monkeypatch.setattr(app.module("shared.write").time, "sleep", lambda _s: None)
    store.races, store.race_on = 3, 1
    with pytest.raises(app.module("shared.errors").DomainViolation) as refused:
        app.module("shared.runtime").get_app().run_register_user("cy@example.org", "Cy")
    assert refused.value.details()["errorCode"] == "CONCURRENT_WRITE"
    assert store.appends == []

