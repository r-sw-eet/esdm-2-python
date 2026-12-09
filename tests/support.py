"""Generate an example of this repo on a target."""

from __future__ import annotations

from pathlib import Path

from esdm2python import gates
from esdm2python.adapters.django import DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
ADAPTERS = [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter]


def model_of(name: str):
    return gates.read(EXAMPLES / name / "model")


def files(adapter, name: str) -> dict[str, str]:
    """Every emitted file of example `name` on `adapter` (a class or an instance)."""
    instance = adapter() if isinstance(adapter, type) else adapter
    return instance.generate(model_of(name)).files()
