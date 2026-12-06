"""Every module an emitted file imports from the app itself is emitted too, for every example on
both targets. Catches a worker or route that imports a module only some models get (an
external-systems app without process managers once imported a missing `shared.pm_engine`)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from esdm2python import external as x0010
from esdm2python.adapters.django.adapter import DjangoEventSourcingAdapter
from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from esdm2python.model import create_model, load_directory

EXAMPLES = sorted(p.parent for p in (Path(__file__).resolve().parent.parent / "examples").glob("*/esdmgen.yaml"))


def _local_modules(files: dict[str, str]) -> set[str]:
    out = set()
    for path in files:
        if path.endswith(".py"):
            dotted = path[:-3].replace("/", ".")
            out.add(dotted[: -len(".__init__")] if dotted.endswith(".__init__") else dotted)
    return out


@pytest.mark.parametrize("adapter", [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter])
@pytest.mark.parametrize("example", EXAMPLES, ids=lambda p: p.name)
def test_local_imports_resolve(example, adapter):
    model = create_model(load_directory(example / "model"))
    model.outbound, model.inbound, _ = x0010.load_wiring(x0010.wiring_dir(example / "model"))
    files = adapter().generate(model).files()
    local = _local_modules(files)
    roots = {m.split(".")[0] for m in local}
    missing = []
    for path, text in files.items():
        if not path.endswith(".py"):
            continue
        for node in ast.walk(ast.parse(text, path)):
            if not (isinstance(node, ast.ImportFrom) and node.module and node.level == 0):
                continue
            if node.module.split(".")[0] not in roots:
                continue
            if node.module not in local:
                missing.append(f"{path}: {node.module}")
                continue
            package = files.get(node.module.replace(".", "/") + "/__init__.py")
            for alias in node.names:
                if package is not None and f"{node.module}.{alias.name}" not in local and alias.name not in package:
                    missing.append(f"{path}: {node.module}.{alias.name}")
    assert missing == []
