"""A command whose id is no subject the store holds answers like an unknown aggregate (409
ILLEGAL_TRANSITION while "undefined"), never 500, on both targets; the store's times parse with
any fraction. Each test names the wrong implementation it catches."""

from __future__ import annotations

import pytest

from support import ADAPTERS, files, needs_esdb, run_driver, store_env, write


def test_a_malformed_subject_reads_as_no_events_without_asking_the_store(emitted, monkeypatch):
    # catches the store's 400 for "/copy/$L2" escaping load() as a 500
    store = emitted(files(ADAPTERS[1], "library"))("shared.store")
    monkeypatch.setattr(store, "_run", lambda call: pytest.fail("a malformed subject reached the store"))
    for subject in ("/copy/$L2", "/copy/bad$.~:@ü", "/copy/a b"):
        loaded = store.load(subject)
        assert (loaded.events, loaded.version) == ([], None)


@needs_esdb
def test_the_store_holds_nothing_under_an_unknown_or_malformed_subject(tmp_path):
    # catches the real store's answer to an odd subject read as an error
    app = write(tmp_path, files(ADAPTERS[1], "library"))
    done = run_driver(app, '''
from shared import store
print([store.load(s).version for s in ("/copy/never-written-x1", "/copy/$L2")])
''', store_env(ADAPTERS[1]))
    assert done.stdout.strip() == "[None, None]", done.stderr[-2000:]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_refusals_answer_with_their_status_and_the_family_body(emitted, adapter):
    # catches a refusal answered as a 500 page, or a body without the error code
    imp = emitted(files(adapter, "library"))
    errors = imp("shared.errors")
    assert errors.to_http(errors.IllegalTransition("block-reader", ""), "block-reader") == (
        409, {"error": "CONFLICT", "message": 'block-reader is not allowed while "undefined"',
              "details": {"errorCode": "ILLEGAL_TRANSITION", "command": "block-reader"}})
    status, body = errors.to_http(errors.ConcurrencyConflict("withdraw-copy"), "withdraw-copy")
    assert (status, body["details"]) == (409, {"errorCode": "CONCURRENCY_CONFLICT", "command": "withdraw-copy"})
    status, body = errors.to_http(errors.InvalidId("bad$id"), "add-copy")
    assert (status, body["error"]) == (400, "INVALID_INPUT")
    assert errors.to_http(KeyError("bug"), "add-copy") is None


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_store_times_with_short_fractions_parse(emitted, adapter):
    # catches a parser that fails on "52.2585Z" (fraction cut with the zone letter in it)
    parse = emitted(files(adapter, "library"))("shared.events").parse_time
    assert str(parse("2026-11-28T18:12:52.2585Z")) == "2026-11-28 18:12:52.258500+00:00"
    assert str(parse("2026-11-28T18:12:52.123456789Z")) == "2026-11-28 18:12:52.123456+00:00"
    assert str(parse("2026-11-28T18:12:52Z")) == "2026-11-28 18:12:52+00:00"
    assert str(parse("2026-11-28T18:12:52.5+02:00")) == "2026-11-28 18:12:52.500000+02:00"
