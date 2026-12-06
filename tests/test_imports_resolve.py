"""Every import in the test files resolves, also inside a test that skips without its store or
stack: a gated test that imports removed code fails here instead of rotting unseen."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
OWN = ("esdm2python", "support", "test_")  # code of this repo; `shared.*` lives in emitted apps


def _imports(path: Path):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            yield node.lineno, node.module, [a.name for a in node.names]
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name, []


@pytest.mark.parametrize("path", sorted(TESTS.glob("*.py")), ids=lambda p: p.name)
def test_every_import_of_this_repo_resolves(path):
    # catches an env-gated test whose import of removed code nobody ran
    missing = []
    for line, module, names in _imports(path):
        if not module.startswith(OWN):
            continue
        try:
            loaded = importlib.import_module(module)
        except ImportError as error:
            missing.append(f"{path.name}:{line} {module} ({error})")
            continue
        missing += [f"{path.name}:{line} {module}.{n}" for n in names
                    if n != "*" and not hasattr(loaded, n) and not _submodule(module, n)]
    assert missing == []


def _submodule(module: str, name: str) -> bool:
    try:
        importlib.import_module(f"{module}.{name}")
        return True
    except ImportError:
        return False
