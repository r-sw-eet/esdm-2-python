"""Shared helpers for the tests: generate an example on a target, write it out, and run a
driver script inside the emitted app against real stores.

Real stores come from the environment, and a test that needs one is skipped without it:
ESDM2PYTHON_TEST_PG=host:port (user, password and database `app`), ESDM2PYTHON_TEST_MONGO
(a MongoDB URL) and ESDM2PYTHON_TEST_ESDB=http://host:port (API token `secret`). Each run
gets its own PostgreSQL and MongoDB databases; an EventSourcingDB instance is shared, so a test
on it works on subjects of its own."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from esdm2python import external as x0010
from esdm2python import process_managers as p0006
from esdm2python.adapters.django import DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter
from esdm2python.model import create_model, load_directory

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
ADAPTERS = [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter]

PG = os.environ.get("ESDM2PYTHON_TEST_PG", "")
MONGO = os.environ.get("ESDM2PYTHON_TEST_MONGO", "")
ESDB = os.environ.get("ESDM2PYTHON_TEST_ESDB", "")

needs_pg = pytest.mark.skipif(not (PG and MONGO), reason="ESDM2PYTHON_TEST_PG or _MONGO not set")
CREATED: list[str] = []  # the per-run databases, dropped when the session ends (conftest)

needs_esdb = pytest.mark.skipif(not (ESDB and MONGO), reason="ESDM2PYTHON_TEST_ESDB or _MONGO not set")


def model_of(name: str):
    model_dir = EXAMPLES / name / "model"
    model = create_model(load_directory(model_dir))
    model.outbound, model.inbound, _ = x0010.load_wiring(x0010.wiring_dir(model_dir))
    return model


def files(adapter, name: str) -> dict[str, str]:
    """Every emitted file of example `name` on `adapter` (a class or an instance)."""
    instance = adapter() if isinstance(adapter, type) else adapter
    return instance.generate(model_of(name)).files()


def write(tmp_path: Path, emitted: dict[str, str]) -> Path:
    app = tmp_path / "app"
    for path, text in emitted.items():
        target = app / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return app


def store_env(adapter, database: str | None = None) -> dict[str, str]:
    """The environment that points an emitted app at the test stores, each run on its own databases."""
    name = database or f"t{uuid.uuid4().hex[:10]}"
    CREATED.append(name)
    env = {"MONGO_URL": MONGO, "MONGO_DB": name, "OPS_HEARTBEAT": f"/tmp/{name}.alive"}
    instance = adapter() if isinstance(adapter, type) else adapter
    if instance.store["module_store"] == "postgresql":
        host, _, port = PG.partition(":")
        import psycopg

        with psycopg.connect(host=host, port=port or "5432", dbname="app", user="app", password="app",
                             autocommit=True) as admin:
            admin.execute(f'CREATE DATABASE "{name}"')
        env.update({"DB_HOST": host, "DB_PORT": port or "5432", "DB_NAME": name, "DB_USER": "app",
                    "DB_PASSWORD": "app"})
    else:
        env.update({"ESDB_URL": ESDB, "ESDB_API_TOKEN": "secret"})
    return env


def run_driver(app: Path, source: str, env: dict[str, str], timeout: int = 180) -> subprocess.CompletedProcess:
    """Run `source` with the emitted app on its path and Django set up for it."""
    driver = app.parent / "driver.py"
    driver.write_text("import os, sys\nsys.path.insert(0, sys.argv[1])\n"
                      "os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')\n"
                      "import django\ndjango.setup()\n" + source)
    return subprocess.run([sys.executable, str(driver), str(app)], env={**os.environ, **env},
                          capture_output=True, text=True, timeout=timeout)


def drop_created() -> None:
    """Drop every database this run created, so a long-lived test store never runs out of files."""
    if MONGO and CREATED:
        import pymongo

        with pymongo.MongoClient(MONGO, serverSelectionTimeoutMS=3000) as client:
            for name in CREATED:
                client.drop_database(name)
    if PG and CREATED:
        import psycopg

        host, _, port = PG.partition(":")
        with psycopg.connect(host=host, port=port or "5432", dbname="app", user="app", password="app",
                             autocommit=True) as admin:
            for name in CREATED:
                admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    CREATED.clear()

def definitions_of(model):
    """Exec the emitted `process_managers.py` against this repo's engine: the definitions the
    emitted app gets, with the same record types (a package stub stands in for `shared`)."""
    import sys
    import types

    from esdm2python.runtime import process_manager as pm_engine

    placeholder = sys.modules.pop("shared", None)
    stand_in = types.ModuleType("shared")
    stand_in.__path__ = []
    sys.modules["shared"] = stand_in
    sys.modules["shared.pm_engine"] = pm_engine
    scope: dict = {}
    try:
        exec(compile(p0006.definitions_source(model), "process_managers.py", "exec"), scope)
    finally:
        sys.modules.pop("shared.pm_engine", None)
        sys.modules.pop("shared", None)
        if placeholder is not None:
            sys.modules["shared"] = placeholder
    return scope["DEFINITIONS"]
