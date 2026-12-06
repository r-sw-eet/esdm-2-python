"""The 0001 lint gate (proposal 0001 "esdm lint rules this enables"): the generator checks every
resolved aggregate state machine before it emits anything. Seven rules: five errors abort the
generation, two warnings print and abort only with --strict. Each case runs the real
`generate` command on a copy of the library example, so a gate that is not wired fails too."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import esdm2python

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "library"
# the source pytest imports, so a copy of it under test runs in the subprocess too
SRC = Path(esdm2python.__file__).resolve().parent.parent

CASES = {
    "initial": ("initial: outstanding", "initial: open", 'initial state "open" is not declared in fines'),
    "transition-event": ("{ on: fine-paid, to: paid }", "{ on: fine-settled, to: paid }",
                         'transition "on: fine-settled" names an event the aggregate does not emit'),
    "transition-target": ("{ on: fine-paid, to: paid }", "{ on: fine-paid, to: settled }",
                          'transition "on: fine-paid" targets undeclared state "settled"'),
    "admit-command": ("{ command: waive-fine, from: [outstanding] }", "{ command: forgive-fine, from: [outstanding] }",
                      'admit "forgive-fine" names a command the aggregate does not have'),
    "admit-final": ("{ command: waive-fine, from: [outstanding] }", "{ command: waive-fine, from: [paid] }",
                    'admit "waive-fine" starts from final state "paid"'),
    "unreachable": ("  - { name: waived, final: true }", "  - { name: waived, final: true }\n  - { name: lost }",
                    'state "lost" is unreachable from "outstanding"'),
}


def _app(tmp_path: Path, old: str, new: str) -> Path:
    app = tmp_path / "library"
    shutil.copytree(EXAMPLE, app, ignore=shutil.ignore_patterns("generated"))
    machine = app / "model" / "fine.statemachine.yaml"
    text = machine.read_text()
    assert old in text
    machine.write_text(text.replace(old, new))
    return app


def _generate(app: Path, *flags: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "esdm2python.cli", "generate", str(app), "-o", str(app / "out"),
                           "--skip-lint", *flags],
                          capture_output=True, text=True, env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin"})


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_broken_state_machine_aborts_the_generation(tmp_path, case):
    old, new, message = CASES[case]
    done = _generate(_app(tmp_path, old, new))
    assert done.returncode == 1, done.stdout + done.stderr
    assert message in done.stderr
    assert not (tmp_path / "library" / "out").exists()


def test_a_warning_prints_and_aborts_only_with_strict(tmp_path):
    # a second transition into "paid": two unconditional transitions target one state
    app = _app(tmp_path, "  - { on: fine-waived, to: waived }",
               "  - { on: fine-waived, to: waived }\n  - { on: fine-waived, to: paid }")
    loose = _generate(app)
    assert loose.returncode == 0, loose.stderr
    assert '2 unconditional transitions target "paid"' in loose.stderr
    strict = _generate(app, "--strict")
    assert strict.returncode == 1 and '2 unconditional transitions target "paid"' in strict.stderr


def test_every_example_passes_the_gate():
    from esdm2python import statemachine_lint
    from esdm2python.model import create_model, load_directory

    for model_dir in sorted(EXAMPLE.parent.glob("*/model")):
        errors, _ = statemachine_lint.validate(create_model(load_directory(model_dir)), strict=False)
        assert errors == [], (model_dir.parent.name, errors)
