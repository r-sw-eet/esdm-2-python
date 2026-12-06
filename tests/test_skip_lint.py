"""`esdm lint` is a gate before generation, and `--skip-lint` skips only that external lint: the
generator's own gates (state machines, FEEL, boundaries) still run."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_REFUSING = """#!/bin/sh
echo '[{"ruleId":"esdm/schema","severity":"error","message":"not valid ESDM","location":{"file":"x.yaml","line":1,"column":1}}]'
exit 1
"""


def _generate(app: Path, esdm: Path, *flags: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "ESDM_BIN": str(esdm)}
    return subprocess.run([sys.executable, "-m", "esdm2python.cli", "generate", str(app), "-o", str(app / "out"), *flags],
                          capture_output=True, text=True, env=env, cwd=app)


def _app(tmp_path: Path) -> tuple[Path, Path]:
    app = tmp_path / "library"
    shutil.copytree(ROOT / "examples" / "library", app, ignore=shutil.ignore_patterns("generated"))
    esdm = tmp_path / "esdm"
    esdm.write_text(_REFUSING)
    esdm.chmod(0o755)
    return app, esdm


def test_a_model_esdm_lint_refuses_is_not_generated(tmp_path):
    # catches a generator that never runs the external lint (an invalid model reaches the adapter)
    app, esdm = _app(tmp_path)
    done = _generate(app, esdm)
    assert done.returncode == 1 and "not valid ESDM" in done.stdout
    assert "Model is not valid ESDM" in done.stderr and not (app / "out").exists()


def test_skip_lint_skips_only_the_external_lint(tmp_path):
    # catches --skip-lint that also skips the generator's own gates (a FEEL error then generates)
    app, esdm = _app(tmp_path)
    assert _generate(app, esdm, "--skip-lint").returncode == 0
    model = app / "model" / "circulation.esdm.yaml"
    text = model.read_text()
    broken = text.replace('rule: count(events[type = "loan-renewed"]) <= 2', 'rule: count(events[type = "loan-renewed"]) + loan <= 2')
    assert broken != text
    model.write_text(broken)
    shutil.rmtree(app / "out")
    done = _generate(app, esdm, "--skip-lint")
    assert done.returncode != 0 and not (app / "out" / "python").exists(), done.stdout + done.stderr
