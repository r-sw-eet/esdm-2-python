"""What the family of generators shares with its tests: the vectors and the example models, as
byte-equal copies, and a way to run code inside the app generated from one of them."""

from __future__ import annotations

import functools
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from esdm2python import gates
from esdm2python.adapters.django import DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter
from esdm2python.external import env_names

TESTS = Path(__file__).resolve().parent
# The spec folder: ESDM_EXTENSIONS, else the copy pinned by scripts/spec-pin.sh.
SPEC = Path(os.environ.get("ESDM_EXTENSIONS") or TESTS.parent.parent / "esdm-extensions-pin" / "v0.3.1" / "esdm-extensions")
VECTORS = TESTS / "family" / "vectors"
EXAMPLES = (TESTS / "family" / "examples", TESTS.parent / "examples")
ESDB, POSTGRES = "python-esdb", "python-postgres"
BOTH = (ESDB, POSTGRES)
ADAPTERS = {ESDB: DjangoEventSourcingDbAdapter, POSTGRES: DjangoEventSourcingAdapter}
FULL = os.environ.get("ESDM_TEST_TIER") == "full"
# A body that hangs ends its test instead of the whole run.
ASK_SECONDS = 120


def spec() -> Path:
    if not SPEC.is_dir():
        raise RuntimeError(f"no spec folder at {SPEC}: run scripts/spec-pin.sh")
    return SPEC


def example_dir(target: Path, example: str, edits=()) -> Path:
    """A copy of a shared example, or of one of this repository, with the text edits applied."""
    source = next(root / example for root in EXAMPLES if (root / example).is_dir())
    shutil.copytree(source, target, ignore=shutil.ignore_patterns("generated"), dirs_exist_ok=True)
    for edit in edits:
        file = target / edit["file"]
        if edit["from"] is None and edit["to"] is None:
            file.unlink()
            continue
        if edit["from"] is None:  # a file of the edit's own
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(edit["to"])
            continue
        text = file.read_text()
        assert text.count(edit["from"]) == 1, f"{example}: the edit of {edit['file']} fits not once"
        file.write_text(text.replace(edit["from"], edit["to"]))
    return target


def _generated(folder: Path, target: str) -> dict[str, str]:
    model = gates.read(folder)
    errors = gates.findings(model).errors
    assert not errors, "\n".join(errors)
    return ADAPTERS[target]().generate(model).files()


@functools.cache
def _family_app(example: str, target: str, edits: str, folder: str) -> dict[str, str]:
    with tempfile.TemporaryDirectory(prefix="esdm-example-") as made:
        return _generated(example_dir(Path(made), example, json.loads(edits)) / folder, target)


def family_app(example: str, target: str, edits=(), folder: str = "model") -> dict[str, str]:
    """The files of the app generated from a shared example, with the edits of a test in its model."""
    return dict(_family_app(example, target, json.dumps(list(edits)), folder))


def model_app(yaml: str, target: str) -> dict[str, str]:
    """The files of the app generated from a model a test writes itself."""
    with tempfile.TemporaryDirectory(prefix="esdm-model-") as made:
        (Path(made) / "model.esdm.yaml").write_text(yaml)
        return _generated(Path(made), target)


def write_files(folder: Path, files: dict[str, str]) -> Path:
    for path, text in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text)
    return folder


# Without a base URL an app calls the address of its wiring, a real provider. Nothing listens on port 1.
NO_PROVIDER = "http://127.0.0.1:1"


@functools.cache
def provider_urls() -> dict[str, str]:
    """The variables of every provider that an example calls: its base URL a closed local port, its key a plain text."""
    folders = (path.parent.parent for root in EXAMPLES for path in root.glob("*/external-systems/outbound"))
    names = (name for folder in folders for name in env_names(gates.read(folder / "model", wiring=folder / "external-systems"))
             if not name.endswith("_WEBHOOK_SECRET"))
    return {name: NO_PROVIDER if name.endswith("_BASE_URL") else "test-key" for name in names}


def app_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """The environment of a process of the app; nothing of the test's own settings gets in."""
    kept = {name: value for name, value in os.environ.items() if not name.startswith(("ESDM2PYTHON_", "OTEL_"))}
    return {**kept, **provider_urls(), "DJANGO_SETTINGS_MODULE": "config.settings", "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}


_ASKED = itertools.count(1)


def ask_in(folder: Path, body: str, input=None, env: dict[str, str] | None = None):
    """Runs a body in a new process of the app. It sees `input` and gives its answer with `return`;
    its imports stand at its top and are relative to the root of the app."""
    name = f"ask{next(_ASKED)}"  # two asks of one app may run at once
    lines = body.splitlines()
    head = [line for line in lines if line.startswith(("import ", "from "))]
    rest = [line for line in lines if not line.startswith(("import ", "from "))]
    (folder / f"{name}.input.json").write_text(json.dumps(input))
    (folder / f"{name}.py").write_text("\n".join([
        "import json as _json", "import os as _os", "import django as _django", "_django.setup()", *head,
        f"with open('{name}.input.json') as _file:", "    input = _json.load(_file)",
        "def _body():", *(f"    {line}" for line in rest), "    return None",
        "_answer = _body()",
        f"with open('{name}.answer.part', 'w') as _file:", "    _json.dump(_answer, _file)",
        f"_os.replace('{name}.answer.part', '{name}.answer.json')", "_os._exit(0)", ""]))
    out = subprocess.run([sys.executable, f"{name}.py"], cwd=folder, env=app_env(env), capture_output=True, text=True,
                         timeout=ASK_SECONDS)
    answer = folder / f"{name}.answer.json"
    assert answer.exists(), f"the app gave no answer (exit {out.returncode}):\n{out.stdout[-3000:]}\n{out.stderr[-5000:]}"
    return json.loads(answer.read_text())


def ops_in(folder: Path, args: list[str], env: dict[str, str] | None = None) -> dict:
    """The maintenance command of the app, in a process of its own."""
    out = subprocess.run([sys.executable, "manage.py", "ops", *args], cwd=folder, env=app_env(env), capture_output=True,
                         text=True, timeout=ASK_SECONDS)
    return {"code": out.returncode, "answer": json.loads(out.stdout) if out.stdout.strip() else None, "stderr": out.stderr}


def ask_app(files: dict[str, str], body: str, input=None, env: dict[str, str] | None = None):
    """Like `ask_in`, in an app that is written for this question only."""
    with tempfile.TemporaryDirectory(prefix="esdm-family-") as made:
        return ask_in(write_files(Path(made), files), body, input, env)


def same(a, b) -> bool:
    """Equality of JSON values: 1 and 1.0 are one number, true is none, the order of fields does not count."""
    if isinstance(a, bool) or isinstance(b, bool) or a is None or b is None:
        return a is b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[key], b[key]) for key in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    return isinstance(a, (int, float)) == isinstance(b, (int, float)) and type(a) in (int, float, str) and a == b
