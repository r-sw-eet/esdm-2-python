"""What the generator writes and says: the compose file, modules.json, its command line, and the same bytes every time."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import yaml
from family_app import BOTH, ESDB, POSTGRES, TESTS, example_dir, family_app, write_files

import esdm2python

EXAMPLES = ["commerce", "courses", "directory", "external-systems", "factory", "library", "manufacturing", "orders", "search", "todo", "trials", "users"]
ROOT = TESTS.parent
FAMILY = ROOT.parent / "esdm-extensions"
CLI_NAME = {ESDB: "django-eventsourcingdb", POSTGRES: "django-eventsourcing-postgres"}
both = pytest.mark.parametrize("target", BOTH)


def esdm2python_cli(*args: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "esdm2python.cli", *args], cwd=ROOT, capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": str(ROOT / "src"), **env})


def compose(target: str) -> dict:
    return yaml.safe_load(family_app("library", target)["compose.yaml"])


SECRET = {ESDB: "ESDB_API_TOKEN", POSTGRES: "POSTGRES_PASSWORD"}
HELD = {ESDB: "ESDB_API_TOKEN", POSTGRES: "DB_PASSWORD"}  # the same secret in the api and the worker


def docker_compose(folder: Path, *args: str, **env: str) -> subprocess.CompletedProcess:
    clean = {name: value for name, value in os.environ.items() if name not in SECRET.values()}
    return subprocess.run(["docker", "compose", *args], cwd=folder, env={**clean, **env}, capture_output=True, text=True)


def composed(folder: Path, *files: str, **env: str) -> dict:
    """The services as Docker reads them from these files, or from those it takes by itself."""
    named = [part for file in files for part in ("-f", file)]
    out = docker_compose(folder, *named, "config", "--format", "json", **env)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)["services"]


def published(services: dict) -> dict[str, list[str | None]]:
    return {name: [port.get("host_ip") for port in service["ports"]] for name, service in services.items() if service.get("ports")}


def stores_of(file: dict) -> list[str]:
    return [name for name, service in file["services"].items() if "build" not in service]


# blueprint-test: R7-12.app-starts-after-healthy-stores
@both
def test_api_and_worker_start_after_healthy_stores(target):
    file = compose(target)
    stores = [name for name in stores_of(file) if name not in ("api", "worker")]
    assert sorted(stores) == ["eventstore", "readstore"]
    assert all(len(file["services"][store]["healthcheck"]["test"]) > 1 for store in stores)
    for role in ("api", "worker"):
        assert file["services"][role]["depends_on"] == {store: {"condition": "service_healthy"} for store in stores}


# blueprint-test: R7-12.store-data-is-on-named-volumes
@both
def test_the_data_of_every_store_is_on_a_named_volume(target):
    file = compose(target)
    for store, path in (("eventstore", "/var/lib/esdb" if target == ESDB else "/var/lib/postgresql/data"), ("readstore", "/data/db")):
        mounts = [volume.split(":")[0] for volume in file["services"][store]["volumes"] if volume.split(":")[1] == path]
        assert len(mounts) == 1 and mounts[0] in file["volumes"], (store, mounts)
    if target == ESDB:
        command = file["services"]["eventstore"]["command"]
        assert "--data-directory=/var/lib/esdb" in command and not any("temporary" in part for part in command), command


# blueprint-test: R7-12.postgresql-is-healthy-on-tcp
def test_the_healthcheck_of_postgresql_asks_over_tcp():
    command = " ".join(compose(POSTGRES)["services"]["eventstore"]["healthcheck"]["test"])
    assert re.search(r"pg_isready\b.*-h 127\.0\.0\.1\b", command), command


# blueprint-test: R7-12.one-token-for-store-app-and-healthcheck
def test_the_store_its_healthcheck_the_api_and_the_worker_have_one_token(tmp_path):
    services = composed(write_files(tmp_path, family_app("library", ESDB)))
    check = services["eventstore"]["healthcheck"]["test"]
    asked = check[check.index("--api-token") + 1] if "--api-token" in check else re.search(r"--api-token[= ](\S+)", " ".join(check))[1]
    tokens = [next(part for part in services["eventstore"]["command"] if part.startswith("--api-token=")).removeprefix("--api-token="), asked,
              services["api"]["environment"]["ESDB_API_TOKEN"], services["worker"]["environment"]["ESDB_API_TOKEN"]]
    assert len(set(tokens)) == 1 and len(tokens[0]) >= 32, tokens


# blueprint-test: R10-18.compose-is-safe-to-deploy
@both
def test_only_the_local_file_opens_the_console(target):
    files = family_app("courses", target)
    local = yaml.safe_load(re.sub(r"!(reset|override)", "", files["compose.override.yaml"]))["services"]
    assert "DEV_CONSOLE" not in files["compose.yaml"]
    assert {name: service["environment"]["DEV_CONSOLE"] for name, service in local.items()
            if "DEV_CONSOLE" in service.get("environment", {})} == {"api": "true"}


# blueprint-test: R11-23.compose-needs-its-secret
@both
def test_the_stack_needs_its_secret(target, tmp_path):
    folder, variable = write_files(tmp_path, family_app("library", target)), SECRET[target]
    project = f"esdm2python-test-{uuid.uuid4().hex[:10]}"

    def up(**env: str) -> subprocess.CompletedProcess:
        return docker_compose(folder, "-p", project, "-f", "compose.yaml", "up", "-d", "--wait", "eventstore", **env)

    try:
        without = up()
        assert without.returncode != 0 and variable in without.stderr, without.stderr
        assert up(**{variable: ""}).returncode != 0
        given = up(**{variable: "a-secret-of-this-test-with-32-characters"})
        assert given.returncode == 0, given.stderr
    finally:
        docker_compose(folder, "-p", project, "-f", "compose.yaml", "down", "-v", **{variable: "x"})

    deployed, local = composed(folder, "compose.yaml", **{variable: "given"}), composed(folder)
    assert published(deployed) == {"api": [None]}
    assert published(local) == {"eventstore": ["127.0.0.1"], "readstore": ["127.0.0.1"], "api": ["127.0.0.1"]}
    for role in ("api", "worker"):
        assert deployed[role]["environment"][HELD[target]] == "given"
        assert len(local[role]["environment"][HELD[target]]) > 1
    if target == POSTGRES:
        assert local["eventstore"]["environment"]["POSTGRES_PASSWORD"] == local["api"]["environment"]["DB_PASSWORD"]


# blueprint-test: R10-19.files-of-the-last-generation-go
@both
def test_files_of_the_last_generation_go(target, tmp_path):
    app, out, name = example_dir(tmp_path / "app", "courses"), tmp_path / "out", CLI_NAME[target]

    def generate() -> set[str]:
        done = esdm2python_cli("generate", str(app), "--out", str(out), "--target", name, "--skip-lint")
        assert done.returncode == 0, done.stdout + done.stderr
        (folder,) = out.glob("*/")
        return {str(file.relative_to(folder)) for file in folder.rglob("*") if file.is_file()}

    with_policy = generate()
    (folder,) = out.glob("*/")
    (folder / "notes.txt").write_text("mine")
    (folder.parent / "keep").write_text("mine")
    with (folder / ".generated-files").open("a") as listed:
        listed.write("../keep\n")
    for file in (app / "model").glob("*.yaml"):
        file.write_text("\n---\n".join(doc for doc in file.read_text().split("\n---\n") if "\nkind: policy\n" not in f"\n{doc}\n"))
    without = generate()
    gone = with_policy - without
    assert gone and any("polic" in path for path in gone), gone
    assert (folder / "notes.txt").read_text() == (folder.parent / "keep").read_text() == "mine"
    listed = (folder / ".generated-files").read_text().splitlines()
    assert listed == sorted(without - {"notes.txt", ".generated-files"})


# blueprint-test: R6-5.modules-json-names-versions
@both
def test_modules_json_names_the_versions_of_the_generator_and_the_blueprint(target):
    given = json.loads(family_app("todo", target)["modules.json"])
    catalog = json.loads((FAMILY / "blueprint" / "tests.json").read_text())
    assert (given["generatorVersion"], given["blueprint"]) == (esdm2python.__version__, catalog["blueprint"])
    lines = {re.fullmatch(r"(\d+\.\d+)\.\d+", given[name])[1] for name in ("generatorVersion", "blueprint")}
    assert len(lines) == 1


# blueprint-test: P1001-5.modules-json-passes-the-check
@both
def test_modules_json_of_every_example_passes_the_check_of_the_module_map(target, tmp_path):
    for example in EXAMPLES:
        app = write_files(tmp_path / example, family_app(example, target))
        out = subprocess.run([sys.executable, FAMILY / "conformance" / "modules.py", "check", app, "--mode", "enforce"], capture_output=True, text=True)
        assert out.returncode == 0, f"{example}: {out.stdout}{out.stderr}"


# blueprint-test: P1001-5.generation-is-deterministic
@both
def test_two_runs_write_the_same_bytes(target, tmp_path):
    def written(app: Path, run: int) -> dict[str, bytes]:
        out = tmp_path / f"{app.name}-{run}"
        done = esdm2python_cli("generate", str(app), "--out", str(out), "--target", CLI_NAME[target], "--skip-lint", PYTHONHASHSEED=str(run))
        assert done.returncode == 0, done.stdout + done.stderr
        return {str(file.relative_to(out)): file.read_bytes() for file in out.rglob("*") if file.is_file()}

    for example in EXAMPLES:
        app = example_dir(tmp_path / example, example)
        first, second = written(app, 1), written(app, 2)
        assert any(name.endswith("/modules.json") for name in first)
        assert first == second, example


# blueprint-test: R7-13.targets-json-has-three-keys
def test_targets_json_lists_every_target_with_name_description_and_slug(tmp_path):
    listed = esdm2python_cli("targets", "--json")
    assert listed.returncode == 0
    targets = json.loads(listed.stdout)
    assert {t["name"] for t in targets} == set(CLI_NAME.values())
    app = example_dir(tmp_path / "todo", "todo")
    for target in targets:
        assert sorted(target) == ["description", "name", "slug"]
        assert all(isinstance(value, str) and value for value in target.values())
        done = esdm2python_cli("generate", str(app), "--out", str(tmp_path / target["slug"]), "--target", target["name"], "--skip-lint")
        assert done.returncode == 0, done.stdout + done.stderr


# blueprint-test: R7-19.slug-names-the-store
def test_every_slug_names_its_generator_and_its_store(tmp_path):
    listed = esdm2python_cli("targets", "--json")
    assert listed.returncode == 0
    targets = json.loads(listed.stdout)
    short = {"eventsourcingdb": "esdb", "postgresql": "postgres"}
    app = example_dir(tmp_path / "todo", "todo")
    for target in targets:
        done = esdm2python_cli("generate", str(app), "--target", target["slug"], "--skip-lint")
        assert done.returncode == 0, done.stdout + done.stderr
        modules = json.loads((app / "generated" / target["slug"] / "modules.json").read_text())
        assert target["slug"] == f"python-{short[modules['eventStore']]}" == modules["target"]
    assert sorted(t["slug"] for t in targets) == ["python-esdb", "python-postgres"]


def refused(tmp_path: Path, edit: dict, *flags: str) -> str:
    """What the generator says when it refuses a model; it wrote nothing."""
    app, out = example_dir(tmp_path / "app", "todo", [edit]), tmp_path / "out"
    done = esdm2python_cli("generate", str(app), "--out", str(out), "--target", CLI_NAME[ESDB], *flags)
    assert (done.returncode, out.exists()) == (1, False), done.stdout + done.stderr
    return done.stdout + done.stderr


# blueprint-test: R7-1.unknown-lifecycle-is-refused
def test_a_lifecycle_nobody_knows_is_refused_and_nothing_is_written(tmp_path):
    text = (ROOT / "examples" / "todo" / "model" / "todo.esdm.yaml").read_text()
    command = next(doc for doc in text.split("\n---\n") if "\nkind: command\n" in f"\n{doc}" and "\nname: add-task\n" in doc)
    edited = (re.sub(r"(esdm-extensions\.io/lifecycle:) \w+", r"\1 explode", command) if "esdm-extensions.io/lifecycle:" in command
              else command + "\nmetadata:\n  annotations:\n    esdm-extensions.io/lifecycle: explode")
    said = refused(tmp_path, {"file": "model/todo.esdm.yaml", "from": command, "to": edited}, "--skip-lint")
    assert "explode" in said and "add-task" in said, said


# blueprint-test: R9-14.every-finding-is-printed
def test_every_finding_is_printed(tmp_path):
    model = "model/courses.esdm.yaml"
    app, out = example_dir(tmp_path / "app", "courses", [
        {"file": model, "from": "readModel: notices", "to": "readModel: notes"},
        {"file": model, "from": "rule: seats >= 1", "to": "rule: places >= 1"},
        {"file": model, "from": "rule: price > 0", "to": "rule: price"},
        {"file": "model/course.statemachine.yaml", "from": "minimum-changed, ", "to": ""},
    ]), tmp_path / "out"
    done = esdm2python_cli("generate", str(app), "--out", str(out), "--target", CLI_NAME[ESDB], "--skip-lint")
    said = re.findall(r"^ *((?:error|warning) (?:core|\d{4} [EW]\d+)): ", done.stdout + done.stderr, re.M)
    assert (done.returncode, out.exists()) == (1, False)
    assert sorted(said) == ["error 0002 E2", "error 0002 E4", "error core", "warning 0001 W1"], done.stdout + done.stderr


# blueprint-test: S3-generator.external-lint-refusal-writes-nothing
def test_a_model_the_external_lint_refuses_writes_nothing(tmp_path):
    said = refused(tmp_path, {"file": "model/todo.esdm.yaml", "from": "kind: bounded-context", "to": "kind: bounded-contexts"})
    assert "value must be one of" in said and "todo.esdm.yaml" in said, said


# blueprint-test: R11-22.compose-waits-for-the-stop
@both
def test_compose_gives_the_app_the_time_it_takes_to_stop(target):
    services = compose(target)["services"]
    assert [services[role]["stop_grace_period"] for role in ("api", "worker")] == ["15s", "15s"]
