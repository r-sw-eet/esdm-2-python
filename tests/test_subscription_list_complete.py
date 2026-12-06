"""`/health/subscriptions` lists every subscription the model declares: each read model, policy,
process manager feed (`pm_<m>_1`) and event handler, on every example and both targets."""

from __future__ import annotations

import ast
import re

import pytest

from support import ADAPTERS, EXAMPLES, files, model_of


def _snake(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def _declared(model) -> set[str]:
    ids = {f"{_snake(rm.name)}_1" for c in model.bounded_contexts for rm in c.read_models}
    ids |= {f"policy_{_snake(p.name)}_1" for p in model.policies}
    ids |= {f"pm_{_snake(p.name)}_1" for p in model.process_managers}
    ids |= {f"handler_{_snake(h.name)}_1" for h in model.event_handlers}
    return ids


def _ids(source: str) -> list[str]:
    node = next(n for n in ast.parse(source).body if isinstance(n, ast.Assign) and n.targets[0].id == "IDS")
    return ast.literal_eval(node.value)


@pytest.mark.parametrize("adapter", ADAPTERS, ids=["python", "python-esdb"])
@pytest.mark.parametrize("example", sorted(p.parent.name for p in EXAMPLES.glob("*/esdmgen.yaml")))
def test_every_declared_subscription_is_listed(adapter, example):
    # catches a list that leaves out the process managers' feeds (or any other kind)
    emitted = files(adapter, example)
    ids = _ids(emitted["shared/cursor.py"])
    assert sorted(ids) == sorted(_declared(model_of(example)))
    assert "rule.subscriptions(cursor.IDS, found)" in emitted["shared/health.py"]  # the view lists IDS
