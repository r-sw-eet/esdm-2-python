"""The generator writes the same bytes on every run: no emitted file depends on set order (Python
salts str hashes per process) or on the order a directory lists its files."""

from __future__ import annotations

import json
import os
import subprocess
import sys

from support import ROOT

_DIGESTS = r'''
import hashlib, json, sys
sys.path.insert(0, sys.argv[1])
from support import ADAPTERS, EXAMPLES, files

out = {}
for example in sorted(p.parent.name for p in EXAMPLES.glob("*/esdmgen.yaml")):
    for adapter in ADAPTERS:
        for path, text in sorted(files(adapter, example).items()):
            out[f"{example}/{adapter.__name__}/{path}"] = hashlib.sha256(text.encode()).hexdigest()
print(json.dumps(out))
'''


def _digests(seed: str) -> dict[str, str]:
    env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(ROOT / "src")}
    done = subprocess.run([sys.executable, "-c", _DIGESTS, str(ROOT / "tests")], env=env,
                          capture_output=True, text=True, timeout=300, check=True)
    return json.loads(done.stdout)


def test_two_runs_with_different_hash_seeds_emit_the_same_bytes():
    # catches an emitted file (modules.json, an import list) built from a set or a dict in hash order
    first, second = _digests("1"), _digests("2")
    assert first.keys() == second.keys()
    assert [path for path in first if first[path] != second[path]] == []
