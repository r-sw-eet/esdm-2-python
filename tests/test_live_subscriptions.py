"""Subscriptions, their failure rule and their status, in a generated app on real stores."""

from __future__ import annotations

import json
import signal
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from live import both, free_port, live_app, opened


def declared(files: dict[str, str]) -> None:
    """The app knows the subscription of the tests as one of its own, so its maintenance command takes the id."""
    text = files["shared/cursor.py"]
    assert "\nIDS = [" in text
    files["shared/cursor.py"] = text.replace("\nIDS = [", '\nIDS = ["rows_1", ', 1)


THREE = """
boot()
ensure()
feed3()
pauses = record_pauses()
runs = {}
def count(event):
    runs[event.id] = runs.get(event.id, 0) + 1
    return runs[event.id]
"""


# blueprint-test: R5-3.subscription-count-survives-a-status-outage
@both
def test_a_failure_count_the_read_store_loses_once_is_written_again(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
lost = []
def see(call):
    if call.op == "update_one" and any(k.startswith("failures.") for k in call.args[1].get("$set", {})):
        lost.append(1)
        if len(lost) == 1:
            raise lost_read_store()
on_mongo(see)
counted = []
def handle(event):
    count(event)
    counted.append((subscription_record("rows_1").get("failures") or {}).get(str(event.id), 0))
    raise RuntimeError("broken")
subscribe(handle=handle, key=lambda event: "one")
until_state("halted")
return {"lost": len(lost) > 1, "counted": counted, "runs": sum(runs.values()), "state": status()["state"], "attempts": status()["attempts"]}
""")
    assert got == {"lost": True, "counted": [0, 1, 2], "runs": 3, "state": "halted", "attempts": 3}


# blueprint-test: R6-4.any-throw-halts-at-three
@both
def test_whatever_a_handler_throws_halts_after_three_runs_and_the_cursor_stays_before_it(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
class Odd(BaseException):
    pass
def handle(event):
    if event.id == "2":
        count(event)
        raise Odd("just a text")
subscribe(handle=handle)
until_state("halted")
wait(300)
told = status()
return {"runs": runs, "state": told["state"], "attempts": told["attempts"], "event": told["event"]["id"], "cursor": position()}
""")
    assert got == {"runs": {"2": 3}, "state": "halted", "attempts": 3, "event": "2", "cursor": 1}


# blueprint-test: R6-4.stray-interrupt-is-transient
@both
def test_an_interrupt_that_is_no_shutdown_is_retried_and_never_counted(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
attempts = []
def handle(event):
    tries = count(event)
    attempts.append(status()["attempts"])
    if event.id == "2" and tries <= 3:
        raise (KeyboardInterrupt, SystemExit, asyncio.CancelledError)[tries - 1]("cancelled")
subscribe(handle=handle)
until_cursor(3)
until_state("running")
return {"runs": runs, "cursor": position(), "state": status()["state"], "attempts": max(attempts), "last": status()["attempts"]}
""")
    assert got == {"runs": {"1": 1, "2": 4, "3": 1}, "cursor": 3, "state": "running", "attempts": 0, "last": 0}


STOP = """
# the worker as its container starts it, with one subscription of the test in place of its own
import sys
import time

import django

django.setup()
from shared import cursor, feed
from shared.management.commands import worker

def handle(event):
    with open("runs.txt", "a") as file:
        file.write(event.id + "\\n")
    while event.id == "2":  # swallows the stop and goes on
        try:
            time.sleep(0.05)
        except BaseException:
            pass

worker.SUBSCRIPTIONS[:] = [feed.Subscription("rows_1", frozenset(["test.row.a"]), handle, lambda event: "one")]
worker.PROCESS_MANAGERS.clear()
from django.core.management import execute_from_command_line
execute_from_command_line(["manage.py", "worker", *sys.argv[2:]])
"""


# blueprint-test: R6-4.own-stop-ends-the-lane
@both
def test_the_shutdown_of_the_app_ends_a_running_handler_without_a_retry_or_a_count(target):
    with live_app(target, change=declared) as app:
        app.ask("boot()\nfeed3()")
        (app.folder / "stop.py").write_text(STOP)
        runs = app.folder / "runs.txt"
        worker = app.run(sys.executable, "stop.py", WORKER_PROCESSES="1")
        for _ in range(800):
            if runs.exists() and "2" in runs.read_text():
                break
            time.sleep(0.025)
        time.sleep(0.4)
        stopped = time.monotonic()
        worker.signal(signal.SIGTERM)
        assert worker.exit(20) == 0, worker.output()
        assert time.monotonic() - stopped < 12
        assert runs.read_text().split() == ["1", "2"], worker.output()
        again = app.ask("""
boot()
before = subscription_record()
handled = []
subscribe(handle=lambda event: handled.append(event.id))
until_cursor(3)
return {"failures": before.get("failures"), "state": before["state"], "handled": sorted(handled), "cursor": position()}
""")
    assert again == {"failures": None, "state": "running", "handled": ["2", "3"], "cursor": 3}


# blueprint-test: R6-4.escaped-failure-closes-its-event
@both
def test_a_failure_whose_reading_throws_still_closes_its_event_as_halted(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
refused = []
def see(call):
    # the store refuses the halt itself with an error that is no outage, twice
    if call.op == "update_one" and call.args[1].get("$set", {}).get("state") == "halted":
        refused.append(1)
        if len(refused) <= 2:
            raise RuntimeError("the halt cannot be built")
on_mongo(see)
class Unreadable(Exception):
    def __str__(self):
        raise RuntimeError("no reading")
def handle(event):
    if event.id == "2":
        count(event)
        raise Unreadable
subscribe(handle=handle)
until_state("halted")
wait(300)
told = status()
return {"runs": runs, "state": told["state"], "event": told["event"]["id"], "error": told["error"], "cursor": position(),
        "refused": len(refused) > 2, "ended": len(logged("ended"))}
""")
    assert got == {"runs": {"2": 3}, "state": "halted", "event": "2", "error": "unreadable error", "cursor": 1, "refused": True,
                   "ended": 0}


# blueprint-test: R6-7.unreadable-cause-is-fatal
@both
def test_an_unreadable_link_behind_a_refused_connection_makes_the_failure_fatal(target):
    with live_app(target, events=False) as app:
        got = app.ask("""
class Unreadable(Exception):
    def __str__(self):
        raise RuntimeError("no reading")
def around(cause):
    outer = RuntimeError("outer")
    outer.__cause__ = cause
    return outer
refused = lost_event_store()
readable = rule.reading(around(refused))[0]
refused.__cause__ = Unreadable()
return {"told": rule.reading(around(refused)), "readable": readable}
""")
    assert got == {"told": ["fatal", "unreadable error"], "readable": "transient"}


# blueprint-test: P1002-1.transient-is-retried-for-ever
@both
def test_ten_outages_are_retried_with_a_pause_that_doubles_to_30_s_and_nothing_is_counted(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
def handle(event):
    if event.id == "2" and count(event) <= 10:
        raise lost_event_store()
subscribe(handle=handle)
until_cursor(3)
until_state("running")
doc = subscription_record()
return {"runs": runs, "pauses": pauses, "state": doc["state"], "attempts": doc["attempts"], "failures": doc.get("failures", {})}
""")
    assert got == {"runs": {"2": 11}, "pauses": [500, 1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000, 30000],
                   "state": "running", "attempts": 0, "failures": {}}


# blueprint-test: P1002-2.lane-key-runs-under-the-rule
@both
def test_an_event_whose_key_cannot_be_worked_out_halts_after_three_tries_and_is_never_handled(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
handled = []
def key(event):
    if event.id == "2":
        raise RuntimeError("no key")
    return event.subject
subscribe(key=key, handle=lambda event: handled.append(event.id))
until_state("halted")
wait(200)
return {"attempts": status()["attempts"], "event": status()["event"]["id"], "cursor": position(), "handled": handled}
""")
    assert got == {"attempts": 3, "event": "2", "cursor": 1, "handled": ["1"]}


# blueprint-test: P1002-2.outages-between-neither-count-nor-clear
@both
def test_real_outage_real_outage_outage_real_halts_at_the_sixth_run_with_three_counted(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
order = ["real", "outage", "real", "outage", "outage", "real"]
def handle(event):
    if event.id == "2":
        raise lost_event_store() if order[count(event) - 1] == "outage" else RuntimeError("broken")
subscribe(handle=handle)
until_state("halted")
return {"runs": runs, "attempts": status()["attempts"]}
""")
    assert got == {"runs": {"2": 6}, "attempts": 3}


# blueprint-test: P1002-3.halt-wins-over-a-retry
@both
def test_no_late_status_of_a_slower_lane_hides_a_halt(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
ensure()
registry = cursor.REGISTRY
registry.register("rows_1")
ref = lambda one: (one, "test.row.a")
seen = []
def look():
    told = status()
    seen.append([told["state"], told["event"]["id"], told["error"], told["attempts"]])
registry.retrying("rows_1", ref("1"), "slow", 0)
registry.halt("rows_1", ref("2"), "broken", 3)
look()
registry.retrying("rows_1", ref("1"), "slow", 1)
look()
registry.passed("rows_1", ref("1"))
look()
# another worker that does not know of the halt writes its older status late
other = rule.Registry(cursor.MongoStatuses())
other.retrying("rows_1", ref("1"), "late", 0)
look()
return seen
""")
    assert got == [["halted", "2", "broken", 3]] * 4


# blueprint-test: P1002-7.unhandled-event-moves-the-cursor
@both
def test_events_of_other_types_move_the_cursor_without_being_decoded(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
ensure()
append("test.row.a", "/row/1")
append("test.row.b", "/row/1", "no object at all")
append("test.row.b", "/row/2", ["a", None])
handled, keyed_ = [], []
def key(event):
    keyed_.append(event.type)
    return event.subject
subscribe(key=key, handle=lambda event: handled.append(event.type))
last = store.head()
until_cursor(last)
return {"handled": handled, "keyed": keyed_, "last": position() == last, "attempts": status()["attempts"], "state": status()["state"]}
""")
    assert got == {"handled": ["test.row.a"], "keyed": ["test.row.a"], "last": True, "attempts": 0, "state": "running"}


# blueprint-test: P1002-9.keys-run-side-by-side-one-key-in-order
@both
def test_a_slow_event_holds_back_its_own_key_alone_and_the_cursor(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
ensure()
for n in range(5):
    for s in (1, 2, 3, 4):
        append("test.row.a", f"/row/{s}", {"n": n})
every = [int(e["id"]) for e in events()]
done, slow = [], {"on": True, "before": None}
def handle(event):
    if event.position == every[0]:
        wait(500)
        slow.update(before=position(), on=False)
    done.append((event.subject, event.position, slow["on"]))
subscribe(handle=handle)
until_cursor(every[-1])
of = lambda s: [at for subject, at, _ in done if subject == f"/row/{s}"]
return {"others": sum(1 for d in done if d[2]), "order": all(of(s) == sorted(of(s)) and len(of(s)) == 5 for s in (1, 2, 3, 4)),
        "before": slow["before"] is None or slow["before"] < every[0]}
""")
    assert got == {"others": 15, "order": True, "before": True}


# blueprint-test: P1002-9.halt-stops-its-key
@both
def test_a_later_event_of_a_halted_key_waits_for_retry_then_both_run_in_log_order(target):
    with live_app(target, change=declared) as app:
        got = app.ask("""
boot()
ensure()
if not pg:
    append("test.row.none", "/none/0")
for n in range(3):
    append("test.row.a", "/row/a", {"n": n})
record_pauses()
broken, handled = [True], []
def handle(event):
    if event.id == "2" and broken[0]:
        raise RuntimeError("broken")
    handled.append(event.id)
subscribe(handle=handle)
until_state("halted")
wait(300)
before = list(handled)
broken[0] = False
code = ops("retry", "rows_1").code
until_cursor(3)
return {"before": before, "code": code, "handled": handled}
""")
    assert got == {"before": ["1"], "code": 0, "handled": ["1", "2", "3"]}


# blueprint-test: P1002-9.older-events-of-other-keys-finish
@both
def test_a_halt_lets_the_older_event_of_another_key_finish(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
handled = []
def handle(event):
    if event.id == "1":
        wait(300)
    if event.id == "2":
        raise RuntimeError("broken")
    handled.append(event.id)
subscribe(handle=handle)
until_state("halted")
until_cursor(1)
wait(200)
return {"one": "1" in handled, "cursor": position(), "event": status()["event"]["id"]}
""")
    assert got == {"one": True, "cursor": 1, "event": "2"}


# blueprint-test: P1002-9.repair-while-another-lane-writes
@both
def test_retry_while_another_lane_is_in_its_write_the_subscription_goes_on(target):
    with live_app(target, change=declared) as app:
        got = app.ask("""
boot()
ensure()
if not pg:
    append("test.row.none", "/none/0")
append("test.row.a", "/row/a")
append("test.row.a", "/row/b")
record_pauses()
handled, broken, go = [], [True], threading.Event()
def handle(event):
    if event.id == "1":
        go.wait()
    if event.id == "2" and broken[0]:
        raise RuntimeError("broken")
    handled.append(event.id)
subscribe(handle=handle)
until_state("halted")
broken[0] = False
code = ops("retry", "rows_1").code
go.set()
append("test.row.a", "/row/c")
until_cursor(3)
return {"code": code, "handled": sorted(set(handled)), "state": status()["state"]}
""")
    assert got == {"code": 0, "handled": ["1", "2", "3"], "state": "running"}


# blueprint-test: P1002-10.three-real-read-failures-halt
@both
def test_a_read_the_store_refuses_three_times_halts_at_the_cursor(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
ensure()
ensure("rows_2")
coll("subscriptions").update_one({"_id": "rows_2"}, {"$set": {"position": 5}})
record_pauses()
if pg:
    import psycopg
    with psycopg.connect(store.conninfo(), autocommit=True) as sql:
        sql.execute("ALTER TABLE eventstore ALTER COLUMN type TYPE integer USING 0")
else:
    real = store._lines
    store._lines = lambda connection, path, *more, **named: real(connection, path + "?refused", {"none": 1}, *more[1:], **named)
told = []
for one in ("rows_1", "rows_2"):
    subscribe(one)
    until_state("halted", one)
    told.append({k: status(one)[k] for k in ("state", "attempts", "event")})
return told
""")
    assert got == [{"state": "halted", "attempts": 3, "event": {"id": at, "type": "read-after"}} for at in ("start", "5")]


# blueprint-test: P1002-12.passed-earlier-step-keeps-the-count
@both
def test_a_key_step_that_passes_keeps_the_stored_count_of_its_event(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
coll("subscriptions").update_one({"_id": "rows_1"}, {"$set": {"failures.2": 1}})
keys = []
def key(event):
    if event.id == "2":
        keys.append(1)
        if len(keys) == 1:
            raise RuntimeError("no key yet")
    return event.subject
def handle(event):
    if event.id == "2":
        count(event)
        raise RuntimeError("broken")
subscribe(key=key, handle=handle)
until_state("halted")
return {"runs": runs, "keys": len(keys), "attempts": status()["attempts"]}
""")
    assert got == {"runs": {"2": 1}, "keys": 2, "attempts": 3}


# blueprint-test: S1-failure.kinds-and-states-are-the-family-names
@both
def test_the_failure_kinds_and_the_stored_states_have_the_family_names(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
from shared.errors import IllegalTransition
states = [subscription_record()["state"]]
def look():
    state = subscription_record()["state"]
    if state not in states:
        states.append(state)
def handle(event):
    if event.id != "2":
        return
    if count(event) <= 2:
        raise lost_event_store()
    until(lambda: subscription_record()["state"] == "retrying")
    look()
    raise RuntimeError("broken")
subscribe(handle=handle)
until_state("halted")
look()
return {"kinds": [rule.classify(e) for e in (lost_event_store(), IllegalTransition("c", "s"), RuntimeError("x"))], "states": states}
""")
    assert got == {"kinds": ["transient", "refusal", "fatal"], "states": ["running", "retrying", "halted"]}


# blueprint-test: S3-registry.status-names-the-oldest-stuck-event
@both
def test_with_two_stuck_keys_the_status_names_the_older_event(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
ensure("halts_1")
stuck, early = {"1": True, "2": True}, []
def see(call):
    if call.op == "update_one" and call.args[1].get("$set", {}).get("state") == "running" and stuck["1"]:
        early.append(1)
end = on_mongo(see)
def handle(event):
    if stuck.get(event.id):
        raise lost_event_store()
subscribe(handle=handle)
seen = []
def look():
    told = status()
    seen.append([told["state"], told["event"]["id"] if told["event"] else None])
until(lambda: (status()["event"] or {}).get("id") == "1")
wait(200)
look()
stuck["2"] = False
wait(300)
look()
stuck["1"] = False
until_state("running")
look()
end()
first = threading.Event()
def halts(event):
    if event.id == "3":
        return
    if event.id == "1":
        first.wait()
    raise RuntimeError("broken")
subscribe("halts_1", handle=halts)
until_state("halted", "halts_1")
one = status("halts_1")["event"]["id"]
first.set()
wait(1000)
return {"seen": seen, "early": len(early), "halts": [one, status("halts_1")["event"]["id"]]}
""")
    assert got == {"seen": [["retrying", "1"], ["retrying", "1"], ["running", None]], "early": 0, "halts": ["2", "2"]}


# blueprint-test: S3-registry.halt-and-skip-log-critical
@both
def test_a_halt_and_a_skip_log_one_critical_line_each(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
import re
def handle(event):
    if event.id == "2":
        raise RuntimeError("broken")
subscribe(handle=handle)
until_state("halted")
until(lambda: logged("critical"))
halt = [line["message"] for line in logged("critical")]
logs.clear()
app.ops_skip("rows_1", "2")
passed = [line["message"] for line in logged("critical")]
return [[len(lines), "rows_1" in lines[0], bool(re.search("(^|[^0-9])2([^0-9]|$)", lines[0]))] for lines in (halt, passed)]
""")
    assert got == [[1, True, True], [1, True, True]]


# blueprint-test: S3-registry.one-outage-writes-one-status
@both
def test_ten_retries_of_one_outage_write_one_retrying_and_one_running(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
writes = []
def see(call):
    state = call.args[1].get("$set", {}).get("state") if call.op == "update_one" and call.collection == "subscriptions" else None
    if state is not None:
        writes.append(state)
on_mongo(see)
def handle(event):
    if count(event) <= 10 and event.id != "1":
        raise lost_event_store()
subscribe(handle=handle, key=lambda event: "one")
until_cursor(3)
wait(100)
return {"runs": runs, "writes": writes}
""")
    assert got == {"runs": {"1": 1, "2": 11, "3": 11}, "writes": ["retrying", "running", "retrying", "running"]}


# blueprint-test: S3-registry.first-pass-clears-an-older-count
@both
def test_an_event_that_passes_at_once_clears_the_count_an_earlier_worker_stored(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
coll("subscriptions").update_one({"_id": "rows_1"}, {"$set": {"failures.2": 2}})
subscribe()
until_cursor(3)
return subscription_record().get("failures", {})
""")
        assert got == {}
        again = app.ask("""
boot()
ensure()
coll("subscriptions").update_one({"_id": "rows_1"}, {"$set": {"position": 1}})
runs = []
def handle(event):
    if event.id == "2":
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError("broken")
subscribe(handle=handle)
until(lambda: "2" in subscription_record().get("failures", {}))
doc = subscription_record()
return {"state": doc["state"], "failures": doc["failures"]}
""")
    assert again == {"state": "retrying", "failures": {"2": 1}}


# blueprint-test: S3-registry.retry-clears-every-count
@both
def test_retry_clears_the_counts_of_every_event(target):
    with live_app(target, change=declared) as app:
        got = app.ask(THREE + """
append("test.row.a", "/row/4")
coll("subscriptions").update_one({"_id": "rows_1"}, {"$set": {"state": "halted", "event_id": "1", "event_type": "test.row.a",
    "error": "x", "attempts": 3, "failures": {"1": 3, "2": 2, "3": 2}}})
code = ops("retry", "rows_1").code
left = subscription_record().get("failures", {})
counts = {}
def see(call):
    if call.op == "update_one":
        counts.update({k[9:]: v for k, v in call.args[1].get("$set", {}).items() if k.startswith("failures.")})
on_mongo(see)
def handle(event):
    if count(event) == 1 and event.id in ("2", "3"):
        raise RuntimeError("broken")
subscribe(handle=handle)
until_cursor(4)
return {"code": code, "left": left, "counts": counts, "state": status()["state"]}
""")
    assert got == {"code": 0, "left": {}, "counts": {"2": 1, "3": 1}, "state": "running"}


# blueprint-test: S3-registry.retrying-left-by-a-stopped-worker-ends
@both
def test_a_worker_that_starts_on_a_quiet_feed_ends_the_retrying_of_the_one_before_it(target):
    with live_app(target) as app:
        got = app.ask(THREE + """
coll("subscriptions").update_one({"_id": "rows_1"}, {"$set": {"position": 3, "state": "retrying", "event_id": "3",
    "event_type": "read-after", "error": "read ECONNRESET", "attempts": 0}})
before = status()["state"]
subscribe(handle=count)
until_state("running", "rows_1", 15_000)
return {"before": before, "after": status()["state"], "handled": runs}
""")
    assert got == {"before": "retrying", "after": "running", "handled": {}}


# blueprint-test: R7-8.halted-read-is-retried-never-skipped
@both
def test_a_halted_read_is_retried_and_never_skipped(target):
    with live_app(target, change=declared) as app:
        got = app.ask("""
boot()
ensure()
if not pg:
    append("test.row.none", "/none/0")
for n in range(1, 9):
    append("test.row.a", f"/row/{n}")
coll("subscriptions").update_one({"_id": "rows_1"}, {"$set": {"position": 5, "state": "halted", "event_id": "5",
    "event_type": "read-after", "error": "refused", "attempts": 3, "failures": {"read:5": 3}}})
halted = subscription_record()
skipped = ops("skip", "rows_1", "5")
same = subscription_record() == halted
handled = []
subscribe(handle=lambda event: handled.append(event.id))
wait(300)
before = len(handled)
retried = ops("retry", "rows_1")
until_cursor(8)
return {"skip": [skipped.code, skipped.answer["error"]], "same": same, "before": before, "retry": retried.code,
        "state": status()["state"], "handled": sorted(handled)}
""")
    assert got == {"skip": [1, "WRONG_EVENT"], "same": True, "before": 0, "retry": 0, "state": "running", "handled": ["6", "7", "8"]}


# blueprint-test: R7-8.halt-text-names-the-root-cause
@both
def test_the_text_of_a_halt_names_the_outer_error_and_its_root_cause(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
started()
append("library.title.title-cataloged", "/title/t1", {"id": "t1"})
record_pauses()
def handle(event):
    raise RuntimeError("event store refused") from ValueError("schema conflict: amount is missing")
follow("titles_1", key=lambda event: "one", handle=handle)
until_state("halted", "titles_1")
stored = subscription_record("titles_1")["error"]
shown = next(s["error"] for s in get("/health").body["haltedSubscriptions"] if s["id"] == "titles_1")
return ["event store refused" in text and "schema conflict: amount is missing" in text for text in (stored, shown)]
""")
    assert got == [True, True]


# blueprint-test: R7-8.undeclared-subscription-is-not-listed
@both
def test_a_halted_subscription_the_app_no_longer_declares_is_not_listed(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
started()
ids = sorted(cursor.IDS)
rows = coll("subscriptions")
rows.insert_one(subscription_record(ids[0]) | {"_id": "old_rows_1", "state": "halted", "event_id": "1", "event_type": "t",
                                               "error": "x", "attempts": 3})
health, listed = get("/health").body, get("/health/subscriptions").body["subscriptions"]
rows.delete_one({"_id": ids[0]})
told = ops("status")
runs = lambda all_: sorted(s["id"] for s in all_) == ids and all(s["state"] == "running" for s in all_)
return {"named": "old_rows_1" in json.dumps([health, listed, told.answer]), "halted": health["haltedSubscriptions"],
        "overall": health["status"]["subscriptions"], "code": told.code, "http": runs(listed), "cli": runs(told.answer["subscriptions"])}
""")
    assert got == {"named": False, "halted": [], "overall": "OK", "code": 0, "http": True, "cli": True}


STUCK = THREE.replace("ensure()", 'ensure(SID)').replace("feed3()", "if store.head() is None:\n    feed3()") + """
go, outcome, start = threading.Event(), [None], []
def work(event):
    tries = count(event)
    if event.id != "2":
        return
    if tries == 1:
        start.append(time.time())
        go.wait()
    if outcome[0] is not None:
        raise outcome[0]
subscribe(SID, handle=work)
until(lambda: len(runs) == 3)
"""


# blueprint-test: R8-15.event-without-an-answer-shows-as-retrying
@both
def test_an_event_without_an_answer_for_30_s_shows_as_retrying_until_it_passes(target):
    with live_app(target) as app:
        got = app.ask('SID = "rows_1"\n' + STUCK + """
import datetime as dt
advance(28_000)
wait(500)
early = status()["state"]
advance(2_000)
until_state("retrying")
told = status()
shown = {"event": told["event"]["id"], "error": told["error"], "attempts": told["attempts"],
         "since": abs(dt.datetime.fromisoformat(told["since"]).timestamp() - start[0]) < 2, "counted": "failures" in subscription_record()}
slow = lambda ms: [s["id"] for s in rule.degraded([SID], cursor.REGISTRY.statuses.rows(), dt.datetime.fromtimestamp(time.time() + ms / 1000, dt.timezone.utc))]
before, after = slow(299_000), slow(301_000)
go.set()
until_cursor(3)
until_state("running")
wait(500)
return {"early": early, "shown": shown, "before": before, "after": after, "last": [status()["state"], status()["error"]], "runs": runs}
""")
    assert got == {"early": "running", "shown": {"event": "2", "error": "no progress for 30 s", "attempts": 0, "since": True, "counted": False},
                   "before": [], "after": ["rows_1"], "last": ["running", None], "runs": {"1": 1, "2": 1, "3": 1}}


# blueprint-test: R8-15.standstill-ends-in-the-real-failure
@both
def test_a_standstill_that_ends_in_an_error_counts_only_the_error(target):
    with live_app(target) as app:
        got = app.ask('SID = "rows_1"\n' + STUCK + """
advance(30_000)
until_state("retrying")
outcome[0] = RuntimeError("broken")
go.set()
until_state("halted")
told = status()
return {"event": told["event"]["id"], "error": "broken" in told["error"] and "no progress" not in told["error"],
        "attempts": told["attempts"], "runs": runs["2"]}
""")
        assert got == {"event": "2", "error": True, "attempts": 3, "runs": 3}
        outage = app.ask('SID = "rows_2"\n' + STUCK + """
advance(30_000)
until_state("retrying", SID)
outcome[0] = lost_read_store()
go.set()
replaced = until(lambda: "no progress" not in status(SID)["error"])
return {"state": status(SID)["state"], "attempts": status(SID)["attempts"], "replaced": replaced}
""")
    assert outage == {"state": "retrying", "attempts": 0, "replaced": True}


def small_pools(files: dict[str, str]) -> None:
    """One connection in each pool, beside the one that listens for news."""
    def change(path: str, old: str, new: str) -> None:
        assert old in files[path], (path, old)
        files[path] = files[path].replace(old, new)

    change("shared/mongo.py", '"maxPoolSize": 100', '"maxPoolSize": 1')
    if "COMMAND_POOL" in files["shared/store.py"]:
        change("shared/store.py", "COMMAND_POOL = 10", "COMMAND_POOL = 1")
        change("shared/store.py", "FEED_POOL = 3", "FEED_POOL = 1")


# blueprint-test: R8-16.more-work-than-connections-ends
@both
def test_more_commands_and_steps_than_connections_all_end(target):
    with live_app(target, change=small_pools) as app:
        app.ask("boot()\nstarted()")
        port = free_port()
        server = opened(app, port, APP_ROLE="api", WEB_CONCURRENCY="1", GUNICORN_THREADS="32")
        app.manage("worker", APP_ROLE="worker", WORKER_PROCESSES="1")

        def post(command: str, data: dict) -> dict:
            body = {**data, "dueAt": "2099-01-01T00:00:00.000Z", "remindAt": "2098-01-01T00:00:00.000Z"}
            request = urllib.request.Request(f"http://127.0.0.1:{port}/circulation/{command}", json.dumps(body).encode(),
                                             {"content-type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=30) as answer:
                    return json.loads(answer.read())
            except urllib.error.HTTPError as refused:
                raise AssertionError(refused.read().decode() + server.output()[-2000:]) from None

        for _ in range(200):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5).close()
                break
            except OSError:
                time.sleep(0.1)
        start = time.monotonic()
        with ThreadPoolExecutor(32) as pool:
            loans = list(pool.map(lambda n: post("open-loan", {"copyId": f"c{n}", "readerId": f"r{n}", "email": "a@b.example", "title": "T"}),
                                  range(32)))
            list(pool.map(lambda loan: post("renew-loan", {"id": loan["id"]}), loans))
        got = app.ask("""
rows = coll("pm_loan_watch")
until(lambda: rows.count_documents({}) == 32, 20_000)
return {"instances": rows.count_documents({}), "counted": rows.count_documents({"$or": [{"failures": {"$gt": 0}}, {"stepFailures": {"$gt": 0}}]}),
        "subscriptions": coll("subscriptions").count_documents({"$or": [{"failures": {"$exists": True}}, {"state": "halted"}]})}
""")
        took = time.monotonic() - start
    assert got == {"instances": 32, "counted": 0, "subscriptions": 0}
    assert took < 20, took
