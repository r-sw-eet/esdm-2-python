"""The 0007 checks beside the invariant gate: E6 (a command bound to the boundary lacks the payload
field a key reads), W2 (no command publishes a consulted event) and W3 (a key in no criteria)."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from esdm2python import boundaries as b0007
from esdm2python.model import BoundaryKey, Schema, create_model, load_directory

LIBRARY = Path(__file__).resolve().parent.parent / "examples" / "library" / "model"


def _library():
    model = create_model(load_directory(LIBRARY))
    boundary = next(b for b in model.boundaries if b.name == "at-most-two-renewals")
    return model, boundary


def test_a_command_bound_to_the_boundary_that_lacks_the_key_field_is_e6():
    # catches a boundary whose key reads a payload field the command bound to it never carries
    model, boundary = _library()
    loan = model.aggregate("circulation", "loan")
    renew = next(c for c in loan.commands if c.name == "renew-loan")
    loan.commands.append(dataclasses.replace(renew, name="renew-anyway", aggregate=boundary.name, data=Schema()))
    assert 'boundary at-most-two-renewals: command "renew-anyway" lacks "id" (0007 E6)' in b0007.validate(model)


def test_a_consulted_event_no_command_publishes_is_w2():
    # catches a boundary over an event nothing writes: it checks nothing and nobody is told
    model, boundary = _library()
    assert not any("W2" in w for w in b0007.warnings(model))
    loan = model.aggregate("circulation", "loan")
    loan.commands[:] = [c for c in loan.commands if "loan-renewed" not in c.publishes]
    assert 'boundary at-most-two-renewals: no command publishes "loan-renewed" (0007 W2)' in b0007.warnings(model)


def test_a_key_in_no_criteria_is_w3():
    # catches a key that narrows nothing: every record of the consulted events counts
    model, boundary = _library()
    assert not any("W3" in w for w in b0007.warnings(model))
    extra = dataclasses.replace(boundary, keys=(*boundary.keys, BoundaryKey("reader", "command-payload", "readerId")))
    model.boundaries[model.boundaries.index(boundary)] = extra
    assert 'boundary at-most-two-renewals: key "reader" appears in no criteria (0007 W3)' in b0007.warnings(model)


def test_bound_and_guarded_commands_type_the_keys():
    # catches key types read from `command.aggregate == boundary.name` alone: no key got a type
    model, boundary = _library()
    assert b0007.key_types(model, boundary, []) == {"loan": "string"}
