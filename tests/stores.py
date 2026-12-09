"""The real stores of the tests. `scripts/test.sh` starts them and names them in the environment."""

from __future__ import annotations

import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid

ESDB_IMAGE = "thenativeweb/eventsourcingdb:1.3.0"
ESDB_TOKEN = "secret"


def needed(name: str) -> str:
    value = os.environ.get(name, "")
    assert value, f"{name} is not set: run the tests with scripts/test.sh"
    return value


def unique() -> str:
    return "it_" + uuid.uuid4().hex[:12]


def mongo() -> dict[str, str]:
    """A MongoDB database of its own."""
    return {"MONGO_URL": needed("ESDM2PYTHON_TEST_MONGO"), "MONGO_DB": unique()}


def esdb() -> dict[str, str]:
    """The EventSourcingDB all tests share."""
    return {"ESDB_URL": needed("ESDM2PYTHON_TEST_ESDB"), "ESDB_API_TOKEN": ESDB_TOKEN}


def _admin():
    import psycopg

    host, _, port = needed("ESDM2PYTHON_TEST_PG").partition(":")
    return psycopg.connect(host=host, port=port, dbname="app", user="app", password="app", autocommit=True)


def postgres() -> dict[str, str]:
    """A PostgreSQL database of its own."""
    host, _, port = needed("ESDM2PYTHON_TEST_PG").partition(":")
    name = unique()
    with _admin() as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    return {"DB_HOST": host, "DB_PORT": port, "DB_NAME": name, "DB_USER": "app", "DB_PASSWORD": "app"}


def drop(env: dict[str, str]) -> None:
    """Drops the databases of one test, so the stores do not fill up over a run."""
    from pymongo import MongoClient

    with MongoClient(needed("ESDM2PYTHON_TEST_MONGO"), serverSelectionTimeoutMS=5000) as client:
        if "MONGO_DB" in env:
            client.drop_database(env["MONGO_DB"])
    if "DB_NAME" in env:
        with _admin() as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{env["DB_NAME"]}" WITH (FORCE)')


def docker(*args: str) -> str:
    out = subprocess.run(["docker", *args], capture_output=True, text=True, check=False)
    assert out.returncode == 0, f"docker {args[0]}: {out.stderr}"
    return out.stdout.strip()


class FreshEventSourcingDb:
    """An empty EventSourcingDB in a container of its own; its first event has the id 0."""

    def __enter__(self) -> dict[str, str]:
        self.name = f"{os.environ.get('ESDM2PYTHON_TEST_PREFIX') or 'esdm-python'}-esdb-{unique()}"
        docker("run", "-d", "--rm", "--name", self.name, "-p", "127.0.0.1::3000", "--tmpfs", "/tmp:mode=1777", ESDB_IMAGE, "run",
               f"--api-token={ESDB_TOKEN}", "--data-directory-temporary", "--http-enabled", "--https-enabled=false")
        try:
            url = "http://" + docker("port", self.name, "3000/tcp").splitlines()[0]
            for _ in range(400):
                try:
                    with urllib.request.urlopen(url + "/api/v2/system/ping", timeout=2):
                        return {"ESDB_URL": url, "ESDB_API_TOKEN": ESDB_TOKEN}
                except (OSError, urllib.error.URLError):
                    time.sleep(0.025)
            raise AssertionError(f"{self.name} gives no answer")
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_: object) -> None:
        subprocess.run(["docker", "rm", "-f", "-v", self.name], capture_output=True, check=False)


def seeds(count: int) -> list[int]:
    """The seeds of a random test: 1 to `count`, or the one of ESDM_TEST_SEED to run a failure again."""
    one = os.environ.get("ESDM_TEST_SEED")
    return [int(one)] if one else list(range(1, count + 1))
