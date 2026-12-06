"""The read store's answers in the failure rule (blueprint failure.classify): a node stepping down,
shutting down or not yet primary is transient (by code or by retry label), a configuration code is
never transient, and `describe` names the whole chain as `Name CODE: message; caused by ...`."""

from __future__ import annotations

import pytest
from pymongo.errors import OperationFailure

from esdm2python.runtime import subscriptions as rule

TRANSIENT_CODES = [6, 7, 89, 91, 189, 9001, 10107, 11600, 11602, 13435, 13436]


@pytest.mark.parametrize("code", TRANSIENT_CODES)
def test_a_node_going_away_is_transient(code):
    # catches every document store answer taken as an attempt: a primary stepping down halted the feed
    assert rule.classify(OperationFailure("not primary", code=code)) == rule.TRANSIENT


@pytest.mark.parametrize("label", ["RetryableWriteError", "TransientTransactionError", "ResetPool", "PoolRequstedRetry"])
def test_a_retry_label_is_transient(label):
    error = OperationFailure("write failed", code=1, details={"code": 1, "errmsg": "x", "errorLabels": [label]})
    assert rule.classify(error) == rule.TRANSIENT


@pytest.mark.parametrize("code", [13, 18, 68, 85, 86])
def test_a_configuration_code_is_never_transient_even_with_a_retry_label(code):
    # catches an index conflict or refused credentials retried for ever instead of named to an operator
    error = OperationFailure("conflict", code=code, details={"code": code, "errmsg": "x",
                                                             "errorLabels": ["RetryableWriteError"]})
    assert rule.classify(error) == rule.FATAL and rule.configuration(error)


def test_an_other_answer_of_the_store_is_an_attempt():
    assert rule.classify(OperationFailure("bad value", code=2)) == rule.FATAL


def test_describe_names_the_code_and_every_cause():
    class StoreError(Exception):
        sqlstate = "40001"

    try:
        try:
            raise StoreError("could not serialize")
        except StoreError as cause:
            raise RuntimeError("append failed") from cause
    except RuntimeError as error:
        assert rule.describe(error) == "RuntimeError: append failed; caused by StoreError 40001: could not serialize"
