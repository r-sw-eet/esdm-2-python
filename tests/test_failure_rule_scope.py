"""The failure rule covers everything a subscription does per event, and counts only real
failures: decoding an event and finding its lane key are attempts like its handling (3 of them
halt, GET /health names the event), a read of the feed falls under the same rule, a transient
failure neither counts nor clears the count, and only a store that is gone or a lost race is
transient. Each test names the wrong implementation it catches."""

from __future__ import annotations

import logging
import socket

import pytest

from esdm2python.runtime import subscriptions as rule
from support import ADAPTERS, files
from support_b import Lost, feed_app, registry, run_feed

# --- counting ---------------------------------------------------------------------------------


def test_a_transient_failure_between_real_ones_does_not_clear_the_count():
    # catches `failures = 0 if transient`: a bug that alternates with a lost race never halts
    reg, _ = registry(rule)
    errors = iter([KeyError("a"), Lost(), KeyError("b"), Lost(), KeyError("c")])
    calls = []

    def handle():
        calls.append(1)
        error = next(errors, None)
        if error is not None:
            raise error

    assert reg.handle_or_halt("x_1", "9", "t", handle) is False
    assert len(calls) == 5
    halted = reg.statuses.data["x_1"]
    assert (halted["state"], halted["attempts"], halted["error"]) == ("halted", 3, "KeyError: 'c'")


def test_what_is_worked_out_before_handling_runs_under_the_rule(caplog):
    # catches a decode or a lane key computed outside handle_or_halt
    reg, waits = registry(rule)
    answers = iter([Lost(), "lane-7"])

    def compute():
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert reg.value_or_halt("x_1", "3", "t", compute) == rule.Outcome(True, "lane-7", troubled=True)
    assert waits == [0.5] and reg.statuses.data["x_1"]["state"] == "running"

    def broken():
        raise KeyError("readerId")

    with caplog.at_level(logging.CRITICAL, logger="subscriptions"):
        assert reg.value_or_halt("x_1", "4", "fine-charged", broken) == rule.Outcome(False)
    halted = reg.statuses.data["x_1"]
    assert (halted["state"], halted["event_id"], halted["attempts"]) == ("halted", "4", 3)
    # a first failure met outside counts as the first attempt
    reg, _ = registry(rule)
    assert reg.value_or_halt("y_1", "5", "t", broken, KeyError("readerId")) == rule.Outcome(False)
    assert reg.statuses.data["y_1"]["attempts"] == 3


# --- what is transient ------------------------------------------------------------------------


@pytest.mark.parametrize("error, transient", [
    (socket.gaierror(-2, "Name or service not known"), True),
    (TimeoutError("timed out"), True),
    (type("NotPrimaryError", (type("AutoReconnect", (type("ConnectionFailure", (Exception,), {}),), {}),), {})("not primary"), True),
    (ValueError("could not connect the dots: connection refused"), False),  # a text is no evidence
    (type("OperationalError", (Exception,), {})("no such table"), False),  # a class name is none either
    (type("OperationFailure", (Exception,), {"code": 11600})("interrupted"), False),
])
def test_without_a_store_only_an_unreachable_one_or_a_lost_race_is_transient(error, transient):
    # catches the pattern over class names and messages: any text mentioning a connection was retried forever
    assert rule.is_transient(error) is transient


def _store_rule(emitted, adapter):
    imp = emitted(files(adapter, "library"))
    subscriptions, store = imp("shared.subscriptions"), imp("shared.store")
    subscriptions.STORES[:] = [store]
    return subscriptions, store


def test_the_postgres_store_tells_its_driver_errors_apart(emitted):
    # catches a classifier that only holds for hand-made stand-ins, and every OperationalError retried
    psycopg = pytest.importorskip("psycopg")
    sub, store = _store_rule(emitted, ADAPTERS[0])
    transient = [psycopg.OperationalError("connection failed: Connection refused"),
                 psycopg.errors.AdminShutdown("terminating connection"),
                 psycopg.errors.DeadlockDetected("deadlock detected"),
                 psycopg.errors.SerializationFailure("could not serialize access"),
                 psycopg.errors.CannotConnectNow("the database system is starting up"),
                 store.PreconditionFailed(None)]
    fatal = [psycopg.errors.DiskFull("could not extend file"), psycopg.errors.QueryCanceled("statement timeout"),
             psycopg.errors.UndefinedColumn("column does not exist"), psycopg.errors.UniqueViolation("duplicate key"),
             psycopg.InterfaceError("the cursor is closed"), store.EventRefused("check constraint")]
    assert [sub.is_transient(e) for e in transient] == [True] * len(transient)
    assert [sub.is_transient(e) for e in fatal] == [False] * len(fatal)
    for misconfigured in (psycopg.errors.InvalidPassword("password authentication failed"),
                          psycopg.errors.InvalidCatalogName("database does not exist"),
                          psycopg.errors.UndefinedTable("relation eventstore does not exist"),
                          psycopg.OperationalError('connection failed: FATAL:  password authentication failed for user "app"')):
        assert sub.configuration(misconfigured) and not sub.is_transient(misconfigured)
    assert not sub.configuration(psycopg.OperationalError("connection failed: FATAL:  the database system is starting up"))


def test_the_eventsourcingdb_store_tells_its_answers_apart(emitted):
    # catches a 409 read by a substring (a schema refusal retried as a lost race) and a 401 retried
    aiohttp = pytest.importorskip("aiohttp")
    sub, store = _store_rule(emitted, ADAPTERS[1])
    import eventsourcingdb

    lost = store._refusal(409, "state conflict: precondition /preconditions/0 failed", "append")
    refused = store._refusal(409, "schema conflict: data does not match the schema", "append")
    assert isinstance(lost, store.PreconditionFailed) and lost.which == 0
    assert isinstance(refused, store.EventRefused)
    assert sub.is_transient(lost) and not sub.is_transient(refused)
    # the family's FailureKind (nimbus esdbStore): 5xx and 429 unreachable, other 4xx refused
    assert sub.is_transient(store.StoreFailure(503, "unavailable", "read"))
    assert sub.is_transient(store.StoreFailure(500, "internal error", "read"))
    assert sub.is_transient(store.StoreFailure(429, "too many requests", "read"))
    assert not sub.is_transient(store.StoreFailure(400, "bad request", "read"))
    assert [store._refusal(409, t, "append").kind for t in ("state conflict: x", "schema conflict: y")] == ["conflict", "refused"]
    token = store.StoreFailure(401, "unauthorized", "verify the API token")
    assert sub.configuration(token) and not sub.is_transient(token)
    assert sub.is_transient(store.StreamEnded("server-shutting-down"))
    assert sub.is_transient(aiohttp.ServerDisconnectedError())
    assert sub.is_transient(eventsourcingdb.ConnectionStalledError(30.0))
    assert not sub.is_transient(aiohttp.InvalidURL("x"))


def test_an_error_met_while_another_was_handled_is_not_transient():
    # catches a classifier that follows __context__: a bug in a cleanup after a dropped
    # connection was retried forever
    try:
        try:
            raise ConnectionResetError("reset by peer")
        except ConnectionResetError:
            raise KeyError("rowKey")  # noqa: B904
    except KeyError as outer:
        assert outer.__context__ is not None and not rule.is_transient(outer)


# --- the subscription runner: decode, lane key and the read under the rule ----------------------


def _subscription(feed_module, handled: list, key):
    return feed_module.Subscription("fines_1", frozenset({"library.fine.fine-charged"}),
                                    lambda event: handled.append(event.id), key)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_failing_lane_key_halts_the_subscription_on_its_event(emitted, adapter):
    # catches the key computed outside the rule: its error reconnected the feed forever, and
    # neither the log nor GET /health named the event
    feed, feed_module, imp = feed_app(emitted, adapter)
    decoded = imp("shared.events").decoded
    feed.event("library.fine.fine-charged", {"id": "f0", "amount": 1})
    feed.event("library.fine.fine-charged", {"id": "f1", "amount": "one"})  # a mistyped field
    feed.event("library.fine.fine-charged", {"id": "f2", "amount": 2})
    handled: list = []
    sub = _subscription(feed_module, handled, lambda event: decoded(event)["id"])
    assert run_feed(feed_module, sub, lambda: feed.statuses.data.get("fines_1", {}).get("state") == "halted")
    row = feed.statuses.data["fines_1"]
    assert (row["event_id"], row["event_type"], row["attempts"]) == ("1", "library.fine.fine-charged", 3)
    assert "amount is not of type integer" in row["error"]
    assert handled == ["0"] and feed.cursors["fines_1"] == 0


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_lane_key_that_fails_once_for_a_lost_race_goes_on(emitted, adapter):
    # catches a key failure treated as a halt at once, whatever its kind
    feed, feed_module, _ = feed_app(emitted, adapter)
    feed.event("library.fine.fine-charged", {"id": "f0"})
    failures = [Lost()]

    def key(event):
        if failures:
            raise failures.pop()
        return event.data["id"]

    handled: list = []
    assert run_feed(feed_module, _subscription(feed_module, handled, key), lambda: handled == ["0"])
    assert feed.statuses.data["fines_1"]["state"] == "running"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_read_error_retries_on_read_after_and_the_feed_goes_on(emitted, adapter):
    # catches a read error that ended the subscription task, or counted when transient
    feed, feed_module, _ = feed_app(emitted, adapter)
    feed.event("library.fine.fine-charged", {"id": "f0"})
    feed.read_errors = [ConnectionRefusedError(111, "refused"), ConnectionRefusedError(111, "refused")]
    shown: list = []
    put = feed.statuses.put
    feed.statuses.put = lambda sid, fields, unset=(): (shown.append(dict(fields)), put(sid, fields, unset))
    handled: list = []
    assert run_feed(feed_module, _subscription(feed_module, handled, lambda e: e.data["id"]), lambda: handled == ["0"])
    retrying = [s for s in shown if s.get("state") == "retrying"]
    assert retrying and all((s["event_id"], s["event_type"], s["attempts"]) == ("start", "read-after", 0) for s in retrying)
    assert feed.statuses.data["fines_1"]["state"] == "running"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_read_that_keeps_failing_for_real_halts_on_read_after(emitted, adapter):
    # catches a feed that re-read a bad page forever, out of sight of GET /health
    feed, feed_module, _ = feed_app(emitted, adapter)
    feed.read_errors = [ValueError("bad page")] * 5
    sub = _subscription(feed_module, [], lambda e: e.data["id"])
    assert run_feed(feed_module, sub, lambda: feed.statuses.data.get("fines_1", {}).get("state") == "halted")
    row = feed.statuses.data["fines_1"]
    assert (row["event_id"], row["event_type"], row["attempts"]) == ("start", "read-after", 3)
    assert len(feed.read_errors) == 2


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_event_of_a_type_the_handler_does_not_take_only_moves_the_cursor(emitted, adapter):
    # catches an unknown event type (another app's) handed to the handler, or halting the feed
    feed, feed_module, _ = feed_app(emitted, adapter)
    feed.event("other.app.something", "not even an object")
    feed.event("library.fine.fine-charged", {"id": "f1"})
    handled: list = []
    assert run_feed(feed_module, _subscription(feed_module, handled, lambda e: e.data["id"]), lambda: handled == ["1"])
    assert feed.statuses.data.get("fines_1", {}).get("state") in (None, "running")
