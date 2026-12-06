"""The emitted app of both targets: its file set, and its write side, policies and read keys
run in process over an in-memory event store. Each test names the wrong implementation it
catches."""

from __future__ import annotations

import ast
import datetime as dt
import inspect
import json
import subprocess
import sys

import pytest

from esdm2python.adapters.django import DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter
from esdm2python.model import create_model
from support import ADAPTERS, EXAMPLES, files as example_files
from support_a import InProcess, MemoryStore, _metering_documents, write_files

_CORE = "schema.esdm.io/core/v1"
_SCOPE = {"domain": "metering", "boundedContext": "billing", "aggregate": "usage"}

both = pytest.mark.parametrize("adapter", ADAPTERS)


def _id_and(field: str, kind: str = "string") -> dict:
    return {"type": "object", "properties": {"id": {"type": "string"}, field: {"type": kind}},
            "required": ["id", field]}


def _event(module, type_: str, data: dict, position: int = 1):
    return module.StoreEvent(str(position), position, type_, "/x", data, dt.datetime.now(dt.timezone.utc))


@pytest.fixture(params=ADAPTERS, ids=["python", "python-esdb"])
def todo(tmp_path, request):
    store = MemoryStore()
    root = write_files(tmp_path / "app", example_files(request.param, "todo"))
    with InProcess(root, store) as app:
        yield app, store


@pytest.fixture(params=ADAPTERS, ids=["python", "python-esdb"])
def metering(tmp_path, request):
    store = MemoryStore()
    files = request.param().generate(create_model(_metering_documents()), {}).files()
    with InProcess(write_files(tmp_path / "app", files), store) as app:
        yield app, store


# --- the file set -------------------------------------------------------------------------


@both
def test_expected_file_set(adapter):
    # catches a target that still emits the removed ORM read side, its migrations or the old loops
    files = example_files(adapter, "todo")
    for path in [
        "config/settings.py", "config/urls.py", "config/wsgi.py",
        "tasks/aggregates/task.py", "tasks/domain.py", "tasks/application.py", "tasks/projections.py",
        "tasks/finders.py", "tasks/views.py", "tasks/urls.py",
        "shared/errors.py", "shared/cors.py", "shared/runtime.py", "shared/events.py", "shared/store.py",
        "shared/write.py", "shared/mongo.py", "shared/cursor.py", "shared/feed.py", "shared/app.py",
        "shared/health.py", "shared/subscriptions.py", "shared/reaction.py",
        "shared/management/commands/boot.py", "shared/management/commands/worker.py",
        "shared/management/commands/ops.py",
        "dev/views.py", "dev/urls.py", "dev/catalog.json", "tests/test_task_lifecycle.py",
        "manage.py", "Dockerfile", "compose.yaml", "requirements.txt", "Makefile", "start.sh", "ops",
        "modules.json",
    ]:
        assert path in files, f"missing {path}"
    for gone in ["tasks/models.py", "tasks/migrations/0001_initial.py", "shared/engine.py", "shared/esdb.py",
                 "shared/reactions.py", "shared/management/commands/observe.py",
                 "shared/management/commands/eventstore_hashchain.py"]:
        assert gone not in files
    verify = "shared/management/commands/eventstore_verify.py"
    assert (verify in files) == (adapter is DjangoEventSourcingAdapter)


@both
@pytest.mark.parametrize("example", sorted(p.parent.name for p in EXAMPLES.glob("*/esdmgen.yaml")))
def test_every_emitted_python_file_parses(adapter, example):
    # catches a command emitted as a keyword (`def return(...)` for return-loan) or a
    # duplicate argument: a SyntaxError the generator never sees
    for path, text in example_files(adapter, example).items():
        if path.endswith(".py"):
            ast.parse(text, path)


@both
@pytest.mark.parametrize("example", ["todo", "library"])
def test_the_emitted_lifecycle_tests_pass_in_memory(tmp_path, adapter, example):
    # catches a decider, fold or admit table the model's own given-when-then scenarios refute
    root = write_files(tmp_path / "app", example_files(adapter, example))
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                         cwd=root, capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-2000:]


@both
def test_catalog_contract(adapter):
    catalog = json.loads(example_files(adapter, "todo")["dev/catalog.json"])
    assert catalog["domain"] == "todo"
    commands = {c["name"]: c for c in catalog["contexts"][0]["commands"]}
    assert commands["add-task"]["lifecycle"] == "create"
    assert commands["add-task"]["guard"] is None
    assert commands["delete-task"]["lifecycle"] == "delete"
    assert commands["rename-task"]["guard"] == {"from": ["open"], "when": None}
    # 0004 rule: finder row keys must equal the advertised read-model columns
    tasks_rm = next(r for r in catalog["contexts"][0]["readModels"] if r["name"] == "tasks")
    assert [c["name"] for c in tasks_rm["columns"]] == ["id", "title", "completed"]


# --- the write side over the store port -----------------------------------------------------


def test_a_create_appends_on_a_pristine_subject_and_a_mutate_on_the_version_it_read(todo):
    # catches a mutate appending without a version precondition, so a write in between is lost
    app, store = todo
    service = app.module("shared.runtime").get_app()
    task_id = service.run_add_task("Buy milk")
    service.run_rename_task(task_id, "Buy oat milk")
    (s1, e1, p1, _), (s2, e2, p2, _) = store.appends
    assert s1 == s2 == f"/task/{task_id}"
    assert p1 == [store.is_subject_pristine(s1)] and p2 == [store.is_subject_on_version(s1, "1")]
    assert [e.data for e in e1 + e2] == [{"id": task_id, "title": "Buy milk"},
                                         {"id": task_id, "title": "Buy oat milk"}]


def test_a_lost_race_decides_again_and_three_answer_concurrency_conflict(todo, monkeypatch):
    # catches a lost optimistic lock answered at once, or retried forever
    app, store = todo
    service = app.module("shared.runtime").get_app()
    monkeypatch.setattr(app.module("shared.write").time, "sleep", lambda _s: None)
    task_id = service.run_add_task("a")
    store.races = 2
    service.run_rename_task(task_id, "b")
    assert store.load(f"/task/{task_id}").events[-1].data["title"] == "b"
    store.races = 3
    with pytest.raises(app.module("shared.errors").ConcurrencyConflict):
        service.run_rename_task(task_id, "c")


def test_a_mutate_on_an_unknown_or_deleted_task_is_an_illegal_transition(todo):
    # catches a mutate that decides on an empty state, so a rename invents a task
    app, store = todo
    service = app.module("shared.runtime").get_app()
    errors = app.module("shared.errors")
    with pytest.raises(errors.IllegalTransition):
        service.run_rename_task("nobody", "x")
    task_id = service.run_add_task("a")
    service.run_delete_task(task_id)
    with pytest.raises(errors.IllegalTransition):
        service.run_set_completion(task_id, True)
    assert len(store.appends) == 2


def test_an_id_the_store_cannot_hold_is_refused_before_anything_is_stored(todo):
    app, store = todo
    with pytest.raises(app.module("shared.errors").InvalidId):
        app.module("shared.write").create("add-task", "/task/a b", [], "a b")
    assert store.appends == []


def test_refusals_answer_in_the_0004_envelope_and_other_errors_raise(todo):
    # catches a 500 for a domain refusal, or a refusal hidden behind a generic answer
    app, _ = todo
    errors = app.module("shared.errors")
    status, body = errors.to_http(errors.IllegalTransition("rename-task", "deleted"), "rename-task")
    assert status == 409 and body["error"] == "CONFLICT"
    assert body["details"]["errorCode"] == "ILLEGAL_TRANSITION"
    assert errors.to_http(errors.SubjectNotPristine("/task/1"), "add-task")[0] == 409
    assert errors.to_http(errors.ConcurrencyConflict("rename-task"), "rename-task")[0] == 409
    assert errors.to_http(errors.InvalidId("a b"), "rename-task")[0] == 400
    assert errors.to_http(app.module("shared.inputs").BadInput("title", "no"), "add-task")[0] == 400
    assert errors.to_http(RuntimeError("bug"), "add-task") is None


@both
def test_views_answer_creates_with_the_id_and_refusals_through_to_http(adapter):
    views = example_files(adapter, "todo")["tasks/views.py"]
    assert 'JsonResponse({"id": result})' in views
    assert "to_http(error, command)" in views


# --- caller-supplied identity and policies (metering mini model) -------------------------------


def test_a_caller_identity_create_keys_the_subject_by_that_id(metering):
    # catches a caller-supplied id replaced by a minted one, so the source job and its usage
    # never meet, and a second create on it not refused
    app, store = metering
    service = app.module("shared.runtime").get_app()
    assert service.run_record_usage("job-1", 60) == "job-1"
    assert store.appends[0][0] == "/usage/job-1"
    with pytest.raises(app.module("shared.errors").SubjectNotPristine):
        service.run_record_usage("job-1", 61)
    minted = service.run_start_job()
    assert minted and store.appends[-1][0] == f"/job/{minted}"


def test_a_policy_sends_its_command_under_its_cause_once(metering):
    # catches a policy whose command, handled again after a crash, writes a second time
    app, store = metering
    policies, events = app.module("policies"), app.module("shared.events")
    finished = _event(events, app.module("jobs.domain").JOB_FINISHED, {"id": "job-7", "durationSeconds": 5}, 9)
    assert policies.key_meter_finished_job(finished) == "job-7"
    policies.on_meter_finished_job(finished)
    policies.on_meter_finished_job(finished)
    assert len(store.appends) == 1
    subject, recorded, _, cause = store.appends[0]
    assert subject == "/usage/job-7" and recorded[0].data == {"id": "job-7", "durationSeconds": 5}
    assert cause == "policy_meter_finished_job_1:9:0"


def test_a_policy_command_on_a_taken_subject_or_a_lost_race_is_raised(metering, monkeypatch):
    # catches a reactor that read every failure (a lost race too) as "already reacted" and dropped
    # it, or a taken subject (SUBJECT_NOT_PRISTINE, a refusal of the command itself) swallowed
    app, store = metering
    policies, events, errors = app.module("policies"), app.module("shared.events"), app.module("shared.errors")
    service = app.module("shared.runtime").get_app()
    service.run_record_usage("job-8", 1)
    finished = _event(events, app.module("jobs.domain").JOB_FINISHED, {"id": "job-8", "durationSeconds": 5}, 10)
    with pytest.raises(errors.SubjectNotPristine):  # the subject is taken by a request: an attempt
        policies.on_meter_finished_job(finished)
    assert len(store.appends) == 1

    def lost(*_a, **_k):
        raise errors.ConcurrencyConflict("record-usage")

    monkeypatch.setattr(type(service), "run_record_usage", lost)
    with pytest.raises(errors.ConcurrencyConflict):
        policies.on_meter_finished_job(finished)


def test_an_event_of_the_wrong_shape_fails_the_policy_instead_of_sending_garbage(metering):
    app, store = metering
    policies, events = app.module("policies"), app.module("shared.events")
    odd = _event(events, app.module("jobs.domain").JOB_FINISHED, {"id": 7, "durationSeconds": 5})
    with pytest.raises(events.UndecodableEvent):
        policies.on_meter_finished_job(odd)
    assert store.appends == []


@both
def test_policies_without_read_models_still_keep_a_cursor(adapter):
    # catches the cursor-less rescan: without a read model the reactor re-read the whole log
    docs = [d for d in _metering_documents()
            if d.get("kind") not in ("read-model", "query") and d.get("name") != "usage-metering"]
    files = adapter().generate(create_model(docs), {}).files()
    names = json.loads(files["modules.json"])["names"]["subscriptions"]
    assert {"id": "policy_meter_finished_job_1", "kind": "policy", "item": "meter-finished-job",
            "start": "end"} in names
    worker = files["shared/management/commands/worker.py"]
    assert ('feed.Subscription("policy_meter_finished_job_1", frozenset([\'metering.job.job-finished\']), '
            "policies.on_meter_finished_job, policies.key_meter_finished_job)") in worker


@both
def test_identity_param_dodges_model_field_collision(adapter):
    # catches a field that snakes to the reserved identity name: duplicate arguments
    docs = _metering_documents()
    for doc in docs:
        if doc.get("name") in ("usage-recorded", "record-usage"):
            doc["data"]["properties"]["esdmId"] = {"type": "string", "default": ""}
    for path, text in adapter().generate(create_model(docs), {}).files().items():
        if path.endswith(".py"):
            compile(text, path, "exec")


_ADJUST = (
    {"apiVersion": _CORE, "kind": "event", "name": "usage-adjusted", "scope": _SCOPE,
     "data": _id_and("durationSeconds", "integer")},
    {"apiVersion": _CORE, "kind": "command", "name": "adjust-usage", "scope": _SCOPE,
     "data": _id_and("durationSeconds", "integer"), "publishes": ["usage-adjusted"]},
)


@both
def test_carried_identity_mutates_load_the_subject_of_that_id_and_carry_it(tmp_path, adapter):
    # catches a mutate that parses the model id as a stream UUID, or drops it from the event
    store = MemoryStore()
    files = adapter().generate(create_model([*_metering_documents(), *_ADJUST]), {}).files()
    with InProcess(write_files(tmp_path / "app", files), store) as app:
        service = app.module("shared.runtime").get_app()
        service.run_record_usage("job-1", 60)
        service.run_adjust_usage("job-1", 30)
    subject, events, preconditions, _ = store.appends[-1]
    assert subject == "/usage/job-1" and preconditions == [store.is_subject_on_version(subject, "1")]
    assert events[0].data == {"id": "job-1", "durationSeconds": 30}


_LEDGER = (
    {"apiVersion": _CORE, "kind": "event", "name": "entry-logged", "scope": _SCOPE, "data": _id_and("entryNumber")},
    {"apiVersion": _CORE, "kind": "command", "name": "log-entry", "scope": _SCOPE, "data": _id_and("entryNumber"),
     "publishes": ["entry-logged"]},
    {"apiVersion": _CORE, "kind": "read-model", "name": "ledger",
     "scope": {"domain": "metering", "boundedContext": "billing"}, "paradigm": "tabular",
     "schema": {"type": "object", "properties": {"entryNumber": {"type": "string"}, "id": {"type": "string"}},
                "required": ["entryNumber", "id"]},
     "projections": [{"boundedContext": "billing", "aggregate": "usage", "event": "entry-logged",
                      "rule": "Insert a ledger row keyed by entryNumber."}]},
)


@both
def test_a_read_model_keyed_by_a_foreign_field_folds_by_that_field(tmp_path, adapter):
    # catches a row keyed by the aggregate id when the read model's key is another field
    files = adapter().generate(create_model([*_metering_documents(), *_LEDGER]), {}).files()
    with InProcess(write_files(tmp_path / "app", files), MemoryStore()) as app:
        projections, events = app.module("billing.projections"), app.module("shared.events")
        domain = app.module("billing.domain")
        logged = _event(events, domain.ENTRY_LOGGED, {"id": "u1", "entryNumber": "E-9"})
        assert projections.key_ledger(logged) == "E-9"
        recorded = _event(events, domain.USAGE_RECORDED, {"id": "u1", "durationSeconds": 1})
        assert projections.key_ledger(recorded) is app.module("shared.keyed").SKIP


@both
def test_a_create_whose_field_names_the_aggregate_keeps_that_field(tmp_path, adapter):
    # catches `title = TitleState(...)` overwriting the command's `title` argument, so the
    # title-cataloged event carried the state object and the append failed to serialize it
    store = MemoryStore()
    with InProcess(write_files(tmp_path / "app", example_files(adapter, "library")), store) as app:
        service = app.module("shared.runtime").get_app()
        params = inspect.signature(service.run_catalog_title).parameters
        args = {name: (["x"] if "list" in str(p.annotation).lower() else
                       1 if "int" in str(p.annotation) else "Tschick") for name, p in params.items()}
        service.run_catalog_title(**args)
    assert store.appends[0][1][0].data["title"] == "Tschick"


# --- per store ------------------------------------------------------------------------------


def test_postgres_appends_take_the_lock_before_drawing_their_ids_and_notify():
    # catches an id drawn before the append lock, so commits leave id order and a feed skips one
    store = example_files(DjangoEventSourcingAdapter, "todo")["shared/store.py"]
    schema = store.split('SCHEMA = """', 1)[1].split('"""', 1)[0]
    append = schema.split("FUNCTION eventstore_append", 1)[1]
    assert append.index("pg_advisory_xact_lock(p_lock)") < append.index("INSERT INTO eventstore")
    assert "pg_notify('eventstore'" in append
    assert "APPEND_LOCK = 4711" in store
    assert "BEFORE INSERT ON eventstore" in schema and "repeat('0', 64)" in schema


def test_postgres_is_healthy_only_once_it_listens_on_tcp():
    # catches a socket-only pg_isready: it passed against the init-time server, the api
    # connected during the restart and exited with "connection refused"
    assert "pg_isready -h 127.0.0.1" in example_files(DjangoEventSourcingAdapter, "todo")["compose.yaml"]


def test_esdb_target_emits_no_postgres():
    files = example_files(DjangoEventSourcingDbAdapter, "todo")
    assert "psycopg" not in files["requirements.txt"] and "postgres" not in files["compose.yaml"]
