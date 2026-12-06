"""D12: for a policy or process-manager command a lost race is transient, a domain refusal is
final after one send, and a refusal of the command itself (an invalid id, a malformed payload, a
store schema conflict) counts as an attempt: exactly 3 sends, then the instance halts on it."""

from __future__ import annotations

import sys
import types

import pytest

from esdm2python.runtime import process_manager as pm_engine
from esdm2python.runtime import subscriptions as rule
from support import ADAPTERS, files
from test_outbox_halt import DEFINITION, Clock, _round, _sender, _store


@pytest.fixture(params=ADAPTERS, ids=["python", "python-esdb"])
def errors(request, monkeypatch):
    module = types.ModuleType("shared.errors")
    monkeypatch.setitem(sys.modules, "shared.errors", module)
    exec(compile(files(request.param, "library")["shared/errors.py"], "shared/errors.py", "exec"), module.__dict__)
    return module


def _bad_input():
    class BadInput(ValueError):
        pass

    return BadInput("amount must be an integer")


def test_the_domain_refusals_are_final_and_the_command_refusals_are_attempts(errors):
    # catches a malformed command or an invalid id taken as the domain's final no (sent once,
    # dropped), or a domain refusal sent again
    final = [cls for cls in vars(errors).values() if isinstance(cls, type)
             and getattr(cls, "error_code", "") in {"ILLEGAL_TRANSITION", "GUARD_VIOLATION", "INVARIANT_VIOLATION"}]
    assert len(final) == 3
    for cls in final:
        error = cls.__new__(cls)
        assert rule.classify(error) == rule.REFUSAL, cls.__name__
    invalid_id = next(cls for cls in vars(errors).values() if getattr(cls, "error_code", "") == "INVALID_ID")
    assert rule.classify(invalid_id.__new__(invalid_id)) == rule.FATAL
    assert rule.classify(_bad_input()) == rule.FATAL
    lost = next(cls for cls in vars(errors).values() if getattr(cls, "error_code", "") == "CONCURRENCY_CONFLICT")
    assert rule.classify(lost.__new__(lost)) == rule.TRANSIENT


def test_a_subject_not_pristine_answer_to_a_reaction_command_counts_as_an_attempt(errors):
    # catches SUBJECT_NOT_PRISTINE taken as a fourth domain refusal (sent once, dropped): a
    # replayed create is a no-op by its causation before it gets there, so a taken subject is a
    # refusal of the command itself
    taken = next(cls for cls in vars(errors).values() if getattr(cls, "error_code", "") == "SUBJECT_NOT_PRISTINE")
    assert rule.classify(taken("/fine/f1")) == rule.FATAL


def test_a_command_refused_for_itself_is_sent_exactly_three_times_then_halts_on_it():
    # catches a refused command sent for ever, once only, or a halt that does not name it
    store, clock = _store("charge-fine"), Clock()
    send, sent = _sender({"charge-fine": iter([_bad_input() for _ in range(5)])})
    for _ in range(6):
        _round(store, send, clock)
    assert sent == ["charge-fine"] * 3
    halted = pm_engine.halted_instances(DEFINITION, store)
    assert halted[0]["command"] == {"id": "L1:charge-fine", "type": "charge-fine"} and halted[0]["attempts"] == 3
