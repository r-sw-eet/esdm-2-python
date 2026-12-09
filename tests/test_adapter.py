"""The files of the emitted app on both targets."""

from __future__ import annotations

import ast

import pytest

from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from esdm2python.model import create_model
from support import ADAPTERS, EXAMPLES, files as example_files
from support_a import _metering_documents

_CORE = "schema.esdm.io/core/v1"
_SCOPE = {"domain": "metering", "boundedContext": "billing", "aggregate": "usage"}

both = pytest.mark.parametrize("adapter", ADAPTERS)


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
                 "shared/management/commands/eventstore_hashchain.py", "shared/management/commands/eventstore_verify.py"]:
        assert gone not in files


@both
@pytest.mark.parametrize("example", sorted(p.parent.name for p in EXAMPLES.glob("*/esdmgen.yaml")))
def test_every_emitted_python_file_parses(adapter, example):
    # catches a command emitted as a keyword (`def return(...)` for return-loan) or a
    # duplicate argument: a SyntaxError the generator never sees
    for path, text in example_files(adapter, example).items():
        if path.endswith(".py"):
            ast.parse(text, path)


# --- the write side over the store port -----------------------------------------------------


# --- caller-supplied identity and policies (metering mini model) -------------------------------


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


# --- per store ------------------------------------------------------------------------------


def test_esdb_target_emits_no_postgres():
    files = example_files(DjangoEventSourcingDbAdapter, "todo")
    assert "psycopg" not in files["requirements.txt"] and "postgres" not in files["compose.yaml"]
