"""Every FEEL site goes through the same 0002 gates as an admit's `when`: an unknown function or a
wrong arity, arithmetic on a string or boolean (field or literal) and a division by a literal zero
abort the generation. One case per site, since each site is wired on its own: a process manager's
endsWhen, its reaction `set`, its `emit` mapping (an if/then/else value too), and a consistency
boundary's invariant, and a policy's 0005 mapping."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import esdm2python

ROOT = Path(__file__).resolve().parent.parent
# the source pytest imports, so a copy of it under test runs in the subprocess too
SRC = Path(esdm2python.__file__).resolve().parent.parent

CASES = {
    "endsWhen": ("trials", "trials.esdm.yaml", "condition: state.paid = false", "condition: state.paid + 1 = 2",
                 'arithmetic on the boolean field "state.paid"'),
    "set": ("trials", "trials.esdm.yaml", 'rule: \'{ set: { outcome: "subscribed" } }\'',
            'rule: \'{ set: { outcome: "subscribed" * 2 } }\'', "arithmetic on a string literal"),
    "emit-if": ("trials", "trials.esdm.yaml", 'emit: { "move-to-free-plan": { id: state.id } }',
                'emit: { "move-to-free-plan": { id: if state.paid then state.id else state.id / 0 } }',
                "division by a literal zero"),
    "policy-mapping": ("library", "members.esdm.yaml", "esdm-extensions.io/mapping: '{ id: readerId, reason: \"unpaid fee\" }'",
                       "esdm-extensions.io/mapping: '{ id: readerId, reason: if readerId = \"\" then \"x\" else readerId * 2 }'",
                       'arithmetic on the string field "readerId"'),
    # a key is typed by the consulted event field it is compared with, never by the boundary's own name
    "invariant-key": ("library", "circulation.esdm.yaml", 'rule: count(events[type = "loan-renewed"]) <= 2',
                      'rule: count(events[type = "loan-renewed"]) + loan <= 2', 'arithmetic on the string field "loan"'),
    "invariant": ("library", "circulation.esdm.yaml", 'rule: count(events[type = "loan-renewed"]) <= 2',
                  'rule: count(events[type = "loan-renewed"], 1) <= 2', "count takes 1 argument, got 2"),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_feel_error_at_any_site_aborts_the_generation(tmp_path, case):
    example, document, old, new, message = CASES[case]
    app = tmp_path / example
    shutil.copytree(ROOT / "examples" / example, app, ignore=shutil.ignore_patterns("generated"))
    path = app / "model" / document
    text = path.read_text()
    assert old in text, old
    path.write_text(text.replace(old, new))
    done = subprocess.run([sys.executable, "-m", "esdm2python.cli", "generate", str(app), "-o", str(app / "out")],
                          capture_output=True, text=True, env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin"})
    assert done.returncode == 1, done.stdout + done.stderr
    assert message in done.stderr, done.stderr
    assert not (app / "out").exists()
