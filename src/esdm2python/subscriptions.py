"""Event subscriptions of an emitted app: their ids and the failure rule they all follow.

The ids are the family's (proposal 1001 section 4: `<read_model>_1`, `policy_<policy>_1`,
`pm_<manager>_1`, `handler_<handler>_1`), so `GET /health` names the same subscription everywhere.
The rule itself is emitted verbatim as `shared/subscriptions.py` (see `runtime/subscriptions.py`).
"""

from __future__ import annotations

from pathlib import Path

from . import external as x0010
from . import process_managers as p0006
from .model import Model
from .names import snake

RUNTIME_SOURCE = (Path(__file__).resolve().parent / "runtime" / "subscriptions.py").read_text()
KEYED_SOURCE = (Path(__file__).resolve().parent / "runtime" / "keyed.py").read_text()
REACTION_SOURCE = (Path(__file__).resolve().parent / "runtime" / "reaction.py").read_text()


def read_model_id(name: str) -> str:
    return f"{snake(name)}_1"


def policy_id(name: str) -> str:
    return f"policy_{snake(name)}_1"


def renamed_ids(model: Model, policies: list) -> dict[str, str]:
    """Subscription ids proposal 1001 section 4 changed: new id -> the id an older app used, so
    its cursor carries over instead of starting again."""
    return {policy_id(p.name): f"{snake(p.name)}_1" for p in policies}


def process_manager_id(name: str) -> str:
    return f"pm_{snake(name)}_1"


def handler_id(name: str) -> str:
    return f"handler_{snake(name)}_1"


def ids(model: Model, policies: list) -> list[str]:
    """Every subscription of the app, in the order the worker starts them."""
    out = [read_model_id(rm.name) for c in model.bounded_contexts for rm in c.read_models]
    out += [policy_id(p.name) for p in policies]
    out += [process_manager_id(pm.name) for pm in p0006.active(model)]
    out += [handler_id(h) for h in x0010.handler_names(model)]
    return out


def at_end_ids(model: Model, policies: list) -> list[str]:
    """Subscriptions deployed into a running system start at the feed's end (0006 §4); a read
    model starts at the first event, since it is rebuilt from the whole log."""
    return [i for i in ids(model, policies)
            if i not in {read_model_id(rm.name) for c in model.bounded_contexts for rm in c.read_models}]
