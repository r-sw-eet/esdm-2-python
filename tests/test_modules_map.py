"""Every example's emitted app passes the 1001 structure check of esdm-extensions in enforce
mode on both targets: modules.json names every module and function of the map, each function
occurs in the files it names, and its model section matches the model."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from support import ADAPTERS, EXAMPLES, files, write

CHECK = Path(__file__).resolve().parents[2] / "esdm-extensions" / "conformance" / "modules.py"

pytestmark = pytest.mark.skipif(not CHECK.exists(), reason="esdm-extensions is not checked out beside this repo")


@pytest.mark.parametrize("adapter", ADAPTERS)
@pytest.mark.parametrize("example", sorted(p.parent.name for p in EXAMPLES.glob("*/esdmgen.yaml")))
def test_modules_json_passes_the_structure_check(tmp_path, adapter, example):
    # catches a module, function or name the map requires but the app lacks or misnames
    app = write(tmp_path, files(adapter, example))
    run = subprocess.run([sys.executable, str(CHECK), "check", "--mode", "enforce",
                          "--model", str(EXAMPLES / example / "model"), str(app)],
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stdout[-4000:] + run.stderr[-2000:]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_r6_5_modules_json_names_generator_and_blueprint_versions(adapter):
    import json

    import esdm2python
    from esdm2python.adapters.django.modules import BLUEPRINT

    document = json.loads(files(adapter, "todo")["modules.json"])
    assert list(document)[1:4] == ["generator", "generatorVersion", "blueprint"]
    assert document["generatorVersion"] == esdm2python.__version__ == "0.3.0"
    assert document["blueprint"] == BLUEPRINT == "0.3.0"
