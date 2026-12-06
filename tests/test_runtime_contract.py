"""The family runtime contract (proposals 1001 M5, M6 and 1002) on both targets: transient
failures retry with backoff and count nothing, any other failure halts only its own
subscription after 3 tries, counts and halts are stored so a restart keeps them, `ops retry`
and `ops skip` resume, /health reports the halts, a create on a used subject is
SUBJECT_NOT_PRISTINE and a lost race decides again. Each test names the wrong implementation
it catches."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys

import pytest

from esdm2python import subscriptions as s0000
from esdm2python.runtime import subscriptions as rule
from support import ADAPTERS, files, model_of, needs_esdb, needs_pg, run_driver, store_env, write
from support_b import Lost, Refused, Statuses, memory_app, registry, shown

LIBRARY = "library"


# --- the failure rule ------------------------------------------------------------------------


def _handler(*errors):
    left = list(errors)

    def handle():
        if left:
            raise left.pop(0)

    return handle


def test_a_transient_failure_is_retried_with_capped_backoff_until_it_passes():
    # catches a fixed sleep that retried forever without telling a lost race from a bug
    reg, waits = registry(rule)
    assert reg.handle_or_halt("x_1", "7", "copy-checked-out", _handler(*[Lost()] * 9)) is True
    assert waits == [0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]
    assert shown(reg.statuses, "x_1") == ("running", None)
    # a transient failure is shown, never written as a count
    assert not any(name.startswith("failures.") for _, fields, _ in reg.statuses.puts for name in fields)


def test_any_other_failure_halts_its_subscription_after_three_tries(caplog):
    # catches a retry loop that never halts, and a halt nobody hears about
    reg, waits = registry(rule)
    with caplog.at_level(logging.CRITICAL, logger="subscriptions"):
        assert reg.handle_or_halt("loans_1", "42", "loan-opened", _handler(*[KeyError("x")] * 5)) is False
    row = reg.statuses.data["loans_1"]
    assert (row["state"], row["event_id"], row["event_type"], row["attempts"]) == ("halted", "42", "loan-opened", 3)
    assert row["error"] == "KeyError: 'x'"
    assert waits == [0.5, 1.0]
    assert "ops retry loans_1" in caplog.text and "ops skip loans_1 42" in caplog.text


def test_transient_failures_do_not_count_towards_the_halt():
    # catches a counter that halts on 3 failures of any kind
    reg, _ = registry(rule)
    handle = _handler(KeyError("a"), Lost(), Lost(), KeyError("b"), Lost())
    assert reg.handle_or_halt("x_1", "1", "t", handle) is True
    assert reg.statuses.data["x_1"]["state"] == "running"


def test_the_count_of_a_failing_event_survives_a_restart():
    # catches attempts kept in memory only: a crash between tries gave the event 3 fresh ones
    statuses = Statuses()
    pauses: list = []

    class Crash(BaseException):
        pass

    def crash_on_second_pause(seconds):
        if pauses:
            raise Crash()
        pauses.append(seconds)

    first = rule.Registry(statuses, sleep=crash_on_second_pause)
    with pytest.raises(Crash):
        first.handle_or_halt("titles_1", "5", "title-cataloged", _handler(*[KeyError("x")] * 9))
    assert statuses.data["titles_1"]["failures"] == {"5": 2}
    restarted = rule.Registry(statuses, sleep=lambda _: None)
    assert restarted.register("titles_1") is True
    assert restarted.handle_or_halt("titles_1", "5", "title-cataloged", _handler(KeyError("x"))) is False
    assert statuses.data["titles_1"]["attempts"] == 3


def test_a_halt_survives_a_restart_and_only_a_repair_clears_it():
    # catches a restart that cleared the halt: the poisoned event was tried again on every boot
    reg, _ = registry(rule)
    assert reg.handle_or_halt("loans_1", "7", "loan-opened", _handler(*[KeyError("a")] * 3)) is False
    restarted = rule.Registry(reg.statuses, sleep=lambda _: None)
    assert restarted.register("loans_1") is False
    assert shown(reg.statuses, "loans_1") == ("halted", "7")
    assert restarted.retry("fines_1") is None  # not halted: nothing to retry
    assert restarted.retry("loans_1")["event_id"] == "7"
    assert shown(reg.statuses, "loans_1") == ("running", None)
    assert "failures" not in reg.statuses.data["loans_1"]
    assert restarted.register("loans_1") is True


def test_skip_moves_the_cursor_past_the_halted_event_only():
    # catches a skip that names any event, or moves the cursor for a failed read
    reg, _ = registry(rule)
    reg.handle_or_halt("loans_1", "7", "loan-opened", _handler(*[KeyError("a")] * 3))
    assert reg.skip("loans_1", "8") is None
    assert reg.skip("loans_1", "7")["event_id"] == "7"
    assert reg.statuses.moves == [("loans_1", 7)]
    assert shown(reg.statuses, "loans_1") == ("running", None)
    counted: list = []
    for attempt in (1, 2, 3):
        reg.read_or_halt("fines_1", 11, KeyError("bad page"), attempt, counted)
    assert shown(reg.statuses, "fines_1") == ("halted", "11")
    assert reg.statuses.data["fines_1"]["event_type"] == rule.READ_AFTER
    assert reg.skip("fines_1", "11") is None  # a failed read has no event to pass over: only a retry
    assert shown(reg.statuses, "fines_1") == ("halted", "11") and reg.statuses.moves == [("loans_1", 7)]
    assert reg.retry("fines_1") is not None and shown(reg.statuses, "fines_1") == ("running", None)


def test_a_transient_read_error_shows_the_cursor_as_read_after_and_counts_nothing():
    # catches a feed whose read error ended the subscription task, or counted towards a halt
    reg, _ = registry(rule)
    counted: list = []
    for attempt in range(1, 6):
        assert reg.read_or_halt("titles_1", 4, ConnectionRefusedError(111, "refused"), attempt, counted) is True
    row = reg.statuses.data["titles_1"]
    assert (row["state"], row["event_id"], row["event_type"], row["attempts"]) == ("retrying", "4", "read-after", 0)
    reg.read_passed("titles_1", 4)
    assert shown(reg.statuses, "titles_1") == ("running", None)


@pytest.mark.parametrize("error, transient", [
    (Lost(), True),
    (type("ConcurrentWrite", (Exception,), {"details": lambda self: {"errorCode": "CONCURRENT_WRITE"}})(), True),
    (ConnectionRefusedError(111, "Connection refused"), True),
    (type("AutoReconnect", (type("ConnectionFailure", (Exception,), {}),), {})("mongo:27017: [Errno 111]"), True),
    (RuntimeError("wrapped"), False),
    (Refused("not allowed"), False),
    (ValueError("invalid literal for int()"), False),
    (type("OperationFailure", (Exception,), {"code": 121})("Document failed validation"), False),
])
def test_transient_failures_are_lost_races_and_unreachable_stores(error, transient):
    # catches a classifier that retries a bug forever or halts on a store restart
    assert rule.is_transient(error) is transient


def test_a_failure_caused_by_an_unreachable_store_is_transient():
    # catches a classifier that only looks at the outermost exception
    try:
        try:
            raise ConnectionResetError("reset by peer")
        except ConnectionResetError as inner:
            raise RuntimeError("fold failed") from inner
    except RuntimeError as outer:
        assert rule.is_transient(outer)


# --- GET /health ----------------------------------------------------------------------------


def test_health_reports_the_halted_subscriptions():
    # catches a /health that says OK while a projection stopped on an event, or lists it without
    # its state (each entry is in the subscription shape)
    rows = [{"id": "loans_1", "state": "halted", "event_id": "42", "event_type": "loan-opened",
             "error": "KeyError: 'x'", "attempts": 3, "since": "2026-11-30T12:00:00+00:00"},
            {"id": "titles_1", "state": "running"}, {"id": "gone_1", "state": "halted", "event_id": "1"}]
    body = rule.health(["titles_1", "loans_1", "fines_1"], rows, {"eventStore": "OK", "readStore": "OK"})
    assert body["status"] == {"httpApi": "OK", "eventStore": "OK", "readStore": "OK", "subscriptions": "HALTED",
                              "processes": "OK"}
    assert body["haltedSubscriptions"] == [{"id": "loans_1", "state": "halted",
                                            "event": {"id": "42", "type": "loan-opened"},
                                            "error": "KeyError: 'x'", "attempts": 3,
                                            "since": "2026-11-30T12:00:00+00:00"}]
    listing = rule.listing(["titles_1", "loans_1", "fines_1"], rows)
    # only declared ids: a stale row of an id the app no longer has is never listed
    assert [(s["id"], s["state"]) for s in listing] == [("fines_1", "running"), ("loans_1", "halted"),
                                                        ("titles_1", "running")]
    assert all(set(s) == {"id", "state", "event", "error", "attempts", "since"} for s in listing)
    assert rule.health(["titles_1"], [], {})["status"]["subscriptions"] == "OK"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_both_targets_route_health_and_share_subscription_ids(adapter):
    # catches a missing /health and ids that differ between the two stores
    model = model_of(LIBRARY)
    emitted_files = files(adapter, LIBRARY)
    urls = emitted_files["config/urls.py"]
    assert 'path("health", health.health)' in urls
    assert 'path("health/subscriptions", health.health_subscriptions)' in urls
    ids = s0000.ids(model, adapter()._resolvable_policies(model))
    assert {"titles_1", "loans_1", "policy_block_on_fee_1", "pm_loan_watch_1",
            "handler_send_loan_reminder_1"} <= set(ids)
    assert f"IDS = {json.dumps(ids)}" in emitted_files["shared/cursor.py"]
    assert '"policy_block_on_fee_1": "block_on_fee_1"' in emitted_files["shared/cursor.py"]


# --- the write side over the store port ----------------------------------------------------


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_create_on_a_used_subject_answers_subject_not_pristine(emitted, adapter):
    # catches a create that appended a second history to a taken subject
    store, imp = memory_app(emitted, adapter)
    write, errors = imp("shared.write"), imp("shared.errors")
    event = imp("shared.events").DomainEvent("library.title.title-cataloged", {"id": "t1"})
    assert write.create("catalog-title", "/title/t1", [event], "t1") == "t1"
    with pytest.raises(errors.SubjectNotPristine):
        write.create("catalog-title", "/title/t1", [event], "t1")
    assert len(store.of("/title/t1")) == 1
    with pytest.raises(errors.InvalidId):
        write.create("catalog-title", "/title/bad$id", [event], "x")


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_lost_race_decides_again_on_the_new_version(emitted, adapter):
    # catches the lost update: a check-out decided on an available copy landing after another
    store, imp = memory_app(emitted, adapter)
    app = imp("cataloging.application").LibraryApp()
    copy = imp("circulation.domain").copy
    copy_id = app.run_add_copy("t1", "Momo", "Ende", ["Zeit"], "Roman", "Mitte", 51.9, -12.4, "I-1", "S-1")

    def rival(subject):
        state = copy.fold(copy_id, [imp("shared.events").DomainEvent(e["type"], e["data"]) for e in store.of(subject)])
        for event in copy.decide_check_out_copy(state, "r-rival", "rival@example.org", "2026-02-01", "2026-01-25"):
            store.add(subject, event.type, event.data)

    store.race = rival
    with pytest.raises(imp("shared.errors").IllegalTransition):
        app.run_check_out_copy(copy_id, "r-1", "one@example.org", "2026-02-01", "2026-01-25")
    checked_out = [e for e in store.of(copy.subject(copy_id)) if e["type"].endswith("copy-checked-out")]
    assert len(checked_out) == 1  # only the rival's: the loser decided again and was refused
    assert store.appends[-1][0][0] == "on-version"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_subject_that_keeps_moving_answers_concurrency_conflict_after_three_tries(emitted, adapter, monkeypatch):
    # catches an endless retry loop, and lost races decided again in lockstep
    store, imp = memory_app(emitted, adapter)
    app = imp("cataloging.application").LibraryApp()
    write = imp("shared.write")
    pauses: list[float] = []
    monkeypatch.setattr(write.time, "sleep", pauses.append)
    copy_id = app.run_add_copy("t1", "Momo", "Ende", [], "Roman", "Mitte", 51.9, -12.4, "I-1", "S-1")
    load = write.store.load

    def moving(subject):
        loaded = load(subject)
        store.add(subject, "library.copy.unrelated", {})  # a rival write after every read
        return loaded

    write.store.load = moving
    with pytest.raises(imp("shared.errors").ConcurrencyConflict) as raised:
        app.run_withdraw_copy(copy_id, "lost")
    assert raised.value.details()["errorCode"] == "CONCURRENCY_CONFLICT"
    assert len(store.appends) == 1 + 3  # the create, then three attempts
    assert len(pauses) == 2 and all(0 < p < 0.1 for p in pauses)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_unknown_or_malformed_subject_is_an_illegal_transition(emitted, adapter):
    # catches a mutate on a subject without events that appended to it, or a 500 for odd ids
    store, imp = memory_app(emitted, adapter)
    app = imp("cataloging.application").LibraryApp()
    errors = imp("shared.errors")
    for reader in ("missing", "bad$.~:@ü"):
        with pytest.raises(errors.IllegalTransition) as raised:
            app.run_block_reader(reader, "probe")
        assert raised.value.details() == {"errorCode": "ILLEGAL_TRANSITION", "command": "block-reader"}
    assert store.events == []


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_policies_and_send_raise_a_lost_race_and_end_on_a_refusal(emitted, adapter, monkeypatch):
    # catches a reaction that dropped a lost race (never retried) or retried a refusal forever
    _, imp = memory_app(emitted, adapter)
    policies, workers, errors, events = imp("policies"), imp("shared.workers"), imp("shared.errors"), imp("shared.events")
    data = {"id": "c1", "readerId": "r1", "email": "a@b.de", "title": "T", "dueAt": "x", "remindAt": "y",
            "status": "checked-out"}
    event = events.StoreEvent(id="9", position=9, type="library.copy.copy-checked-out", subject="/copy/c1", data=data,
                         time=events.parse_time("2026-01-01T00:00:00Z"))
    for error, raises in ((errors.ConcurrencyConflict("open-loan"), True),
                          (errors.IllegalTransition("open-loan", "x"), False)):
        def run_open_loan(*_args, _error=error):
            raise _error

        fake = type("App", (), {"run_open_loan": staticmethod(run_open_loan),
                                "run_charge_fine": staticmethod(run_open_loan)})()
        monkeypatch.setattr(policies, "get_app", lambda: fake)
        monkeypatch.setattr(workers, "get_app", lambda: fake)
        entry = {"id": "o1", "command": "charge-fine", "data": {"readerId": "r1", "loanId": "l1", "amount": 200}}
        if raises:
            with pytest.raises(type(error)):
                policies.on_open_loan_on_check_out(event)
            with pytest.raises(type(error)):
                workers.send(entry)
        else:
            policies.on_open_loan_on_check_out(event)
            assert workers.send(entry).startswith("IllegalTransition")


# --- against the real stores: what a running worker does -----------------------------------

DRIVER = r'''
import asyncio, json, time
from shared import app as roles, cursor, feed, store
from shared.events import DomainEvent
from shared.mongo import get_db
from shared.runtime import get_app
from shared.management.commands import worker
from shared.management.commands.ops import answer

SUBS = {s.id: s for s in worker.SUBSCRIPTIONS}


def status(sid="titles_1"):
    return next(s for s in cursor.statuses() if s["id"] == sid)


def run(sid, done, seconds=40.0):
    """Run one subscription until `done()` holds or `seconds` pass, then leave it standing."""
    async def main():
        asyncio.get_running_loop().create_task(feed.run(SUBS[sid]))
        deadline = time.time() + seconds
        while time.time() < deadline and not await asyncio.to_thread(done):
            await asyncio.sleep(0.2)

    asyncio.new_event_loop().run_until_complete(main())
    return done()


def poison(on=True):
    if "rm_titles" not in get_db().list_collection_names():
        get_db().create_collection("rm_titles")
    get_db().command({"collMod": "rm_titles", "validator": {"$jsonSchema": {"required": ["poison"]}} if on else {}})


def title(name):
    return get_app().run_catalog_title(name, "A", "isbn", "Roman", 2001, [], "Mitte", 51.9, -12.4, "I", "S")


def row(tid):
    return get_db()["rm_titles"].find_one({"id": tid})


def out(**values):
    print("RESULT " + json.dumps(values, default=str), flush=True)
    os._exit(0)


if os.environ["PHASE"] == "start":
    roles.probe_stores()
    cursor.ensure()
    cursor.save("titles_1", store.head())  # a shared store holds other runs' events: start at its end
'''


def _phase(app, env, phase: str, body: str) -> dict:
    done = run_driver(app, DRIVER + body, {**env, "PHASE": phase})
    lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, f"phase {phase} ended without a result (exit {done.returncode}):\n{done.stdout}\n{done.stderr[-3000:]}"
    return json.loads(lines[-1][len("RESULT "):])


def _stack(tmp_path, adapter):
    return write(tmp_path, files(adapter, LIBRARY)), store_env(adapter)


REAL = [pytest.param(ADAPTERS[0], marks=needs_pg, id="pg"), pytest.param(ADAPTERS[1], marks=needs_esdb, id="esdb")]


@pytest.mark.parametrize("adapter", REAL)
def test_a_halt_survives_a_restart_and_ops_retry_and_skip_move_on(tmp_path, adapter):
    # catches a halt kept in process memory (a restart tried the poisoned event again with
    # fresh attempts), and repair commands that did not resume the subscription
    app, env = _stack(tmp_path, adapter)
    first = _phase(app, env, "start", '''
poison()
tid = title("Momo")
run("titles_1", lambda: status()["state"] == "halted")
out(tid=tid, status=status())
''')
    halted = first["status"]
    assert (halted["state"], halted["attempts"], halted["event"]["type"]) == ("halted", 3, "library.title.title-cataloged")
    restarted = _phase(app, env, "restart", '''
run("titles_1", lambda: False, seconds=5)
code, body = answer(["status"])
out(status=status(), code=code, body=body)
''')
    assert restarted["status"] == halted  # same since, same attempts: nothing was tried again
    assert restarted["code"] == 1
    assert [h["id"] for h in restarted["body"]["haltedSubscriptions"]] == ["titles_1"]
    retried = _phase(app, env, "retry", f'''
poison(False)
code, body = answer(["retry", "titles_1"])
run("titles_1", lambda: row({first["tid"]!r}) is not None)
out(code=code, body=body, row=row({first["tid"]!r}) is not None, status=status())
''')
    assert (retried["code"], retried["row"], retried["status"]["state"]) == (0, True, "running")
    assert retried["body"]["event"] == halted["event"]
    skipped = _phase(app, env, "skip", '''
poison()
bad, good = title("Bad"), title("Good")
run("titles_1", lambda: status()["state"] == "halted")
event = status()["event"]["id"]
poison(False)
wrong, _ = answer(["skip", "titles_1", "999999"])
code, body = answer(["skip", "titles_1", event])
run("titles_1", lambda: row(good) is not None)
out(wrong=wrong, code=code, bad=row(bad) is not None, good=row(good) is not None, status=status(), event=event,
    at=cursor.load("titles_1"))
''')
    assert (skipped["wrong"], skipped["code"]) == (1, 0)
    assert (skipped["bad"], skipped["good"], skipped["status"]["state"]) == (False, True, "running"), skipped


@pytest.mark.parametrize("adapter", REAL)
def test_a_feed_that_cannot_read_shows_retrying_read_after_and_recovers(tmp_path, adapter):
    # catches a read error that ended the feed task (the worker died) or counted towards a halt
    app, env = _stack(tmp_path, adapter)
    bad = {"DB_PORT": "1"} if "DB_HOST" in env else {"ESDB_URL": "http://127.0.0.1:1"}
    good = {k: env[k] for k in bad}
    result = _phase(app, env, "start", f'''
tid = title("Momo")
at = cursor.load("titles_1")
os.environ.update({bad!r})
if hasattr(store, "_POOL"):  # the idle connections were opened with the good settings
    store._POOL.idle.clear()
else:
    store._LOCAL.__dict__.clear()
run("titles_1", lambda: status()["state"] == "retrying", seconds=20)
during = status()
os.environ.update({good!r})
run("titles_1", lambda: row(tid) is not None and status()["state"] == "running")
out(at=at, during=during, row=row(tid) is not None, after=status())
''')
    during = result["during"]
    assert (during["state"], during["event"], during["attempts"]) == (
        "retrying", {"id": "start" if result["at"] is None or result["at"] < 0 else str(result["at"]),
                     "type": "read-after"}, 0)
    assert result["row"] is True and result["after"]["state"] == "running"


@pytest.mark.parametrize("adapter", REAL)
def test_an_event_whose_field_has_another_type_halts_the_projection_on_it(tmp_path, adapter):
    # catches a payload folded as it came: a string year in an integer row field
    app, env = _stack(tmp_path, adapter)
    result = _phase(app, env, "start", '''
import uuid
tid = uuid.uuid4().hex
subject = f"/title/{tid}"
store.written = lambda events: None  # written by an older release, before the write check
store.append(subject, [DomainEvent("library.title.title-cataloged", {"id": tid, "title": "X", "year": "nineteen"})],
             [store.is_subject_pristine(subject)])
at = store.head()
run("titles_1", lambda: status()["state"] == "halted")
out(status=status(), row=row(tid) is not None, at=at)
''')
    halted = result["status"]
    assert (halted["state"], halted["attempts"]) == ("halted", 3)
    assert halted["event"] == {"id": str(result["at"]), "type": "library.title.title-cataloged"}
    assert "year is not of type integer" in halted["error"]
    assert result["row"] is False


@pytest.mark.parametrize("adapter", REAL)
def test_a_role_with_a_wrong_setting_or_an_unknown_host_exits_78(tmp_path, adapter):
    # catches a role that waited forever (or crash-looped) on a setting no retry can fix
    app, env = _stack(tmp_path, adapter)
    if "DB_HOST" in env:
        broken = [{"DB_PASSWORD": "wrong"}, {"DB_HOST": "no-such-host.invalid"}, {"DB_NAME": "no_such_database"}]
    else:
        broken = [{"ESDB_API_TOKEN": "wrong"}, {"ESDB_URL": "http://no-such-host.invalid:3000"}]
    broken.append({"MONGO_URL": "mongodb://no-such-host.invalid:27017"})
    base = {**os.environ, **env, "APP_ROLE": "api"}
    for change in broken:
        done = subprocess.run([sys.executable, "manage.py", "boot"], cwd=app, capture_output=True, text=True,
                              timeout=90, env={**base, **change})
        assert done.returncode == 78, (change, done.stdout, done.stderr[-2000:])
        assert "configuration error" in done.stdout
    fine = subprocess.run([sys.executable, "manage.py", "boot"], cwd=app, capture_output=True, text=True,
                          timeout=90, env=base)
    assert fine.returncode == 0, fine.stdout + fine.stderr[-2000:]
