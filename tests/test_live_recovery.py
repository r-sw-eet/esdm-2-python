"""What a worker does after a stop, a halt, a skip and a restored store, in a generated app on real stores."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from family_app import FULL
from live import both, live_app, on_esdb, on_postgres
from stores import FreshEventSourcingDb
from test_live_subscriptions import declared

full = pytest.mark.skipif(not FULL, reason="full tier")

REMIND, SHELVE, CHARGE = "library.loan.remind-borrower", "library.copy.shelve-copy", "library.fine.charge-fine"
WATCH = """
boot()
started()
pm = LoanWatch()
sent = pm.sends()
types = lambda: sorted(c["type"] for c in sent)
"""
# the state of the engine alone, without an event store
ALONE = """
pm = LoanWatch()
sent = pm.sends()
types = lambda: sorted(c["type"] for c in sent)
"""


def declared_two(files: dict[str, str]) -> None:
    declared(files)
    files["shared/cursor.py"] = files["shared/cursor.py"].replace('"rows_1", ', '"rows_1", "rows_2", ', 1)


# blueprint-test: R11-1.stored-event-comes-before-a-due-timer
@both
def test_a_stored_event_comes_before_a_timer_that_is_due(target):
    with live_app(target) as app:
        got = app.ask(WATCH + """
for one in ("l1", "l2"):
    loan_opened(one)
stored_loan("loan-returned", "l1")
def slow(event):
    if event["type"].endswith("loan-returned") if isinstance(event, dict) else event.type.endswith("loan-returned"):
        wait(2500)
    real(event)
real = next(s for s in subscriptions() if s.id == "pm_loan_watch_1").handle
pm.whole(handle=slow)
until(lambda: len(sent) >= 2)
wait(1000)
return sorted([c["type"], c["data"].get("id")] for c in sent)
""")
    assert got == [[SHELVE, "c-l1"], [REMIND, "l2"]]


# blueprint-test: R11-1.repaired-instance-applies-its-inbox-first
@both
def test_a_repaired_instance_applies_its_inbox_before_a_due_timer(target):
    with live_app(target, events=False) as app:
        got = app.ask(ALONE + """
pm.put(base(state={"id": "l1", "copyId": "c1"}, timers={"remind": DUE}, nextDue=DUE["due"], parked=True))
returned = {**HELD(2), "type": "library.loan.loan-returned", "data": {"id": "l1"}}
pm.inbox.insert_one({"_id": "l1:2", "instance": "l1", "position": 2, "event": returned})
pm.ticks(4)
doc = pm.doc()
return {"sent": types(), "retired": doc["retired"], "timers": doc["timers"]}
""")
    assert got == {"sent": [SHELVE], "retired": True, "timers": {}}


# blueprint-test: R11-1.replay-fires-nothing-early
@both
def test_a_replay_fires_no_timer_of_an_instance_whose_end_is_stored(target):
    with live_app(target) as app:
        got = app.ask(WATCH + """
for n in range(300):
    loan_opened(f"l{n}")
for n in range(300):
    stored_loan("loan-returned", f"l{n}")
pm.whole()
until(lambda: sum(c["type"].endswith("shelve-copy") for c in sent) >= 300, 60_000)
wait(1500)
return {"reminded": sum(c["type"].endswith("remind-borrower") for c in sent), "copies": len({c["data"]["id"] for c in sent})}
""")
    assert got == {"reminded": 0, "copies": 300}


# blueprint-test: R11-1.timer-fires-under-steady-traffic
@both
def test_a_timer_fires_although_the_feed_never_reaches_the_newest_event(target):
    with live_app(target, events=False) as app:
        got = app.ask(ALONE + """
pm.put(base(timers={"remind": DUE}, nextDue=DUE["due"]))
at, asked = [100], []
def newest():
    asked.append(1)
    return at[0]
pm.feed = SimpleNamespace(newest=newest, reached=lambda: at[0] - 15, running=lambda: True)
fired = []
for _ in range(6):
    pm.ticks()
    fired.append(len(sent))
    at[0] += 10
return {"fired": fired, "asked": len(asked)}
""")
    assert got == {"fired": [0, 0, 1, 1, 1, 1], "asked": 1}


# blueprint-test: R11-1.halted-feed-fires-no-timer
@both
def test_no_timer_fires_while_the_feed_stands_behind_the_newest_event(target):
    with live_app(target, events=False) as app:
        got = app.ask(ALONE + """
pm.put(base(timers={"remind": DUE}, nextDue=DUE["due"]))
pm.put(base(_id="l2", state={"id": "l2"}, outbox=[CHARGE]))
at = [8]
pm.feed = SimpleNamespace(newest=lambda: 9, reached=lambda: at[0], running=lambda: True)
told = []
pm.ticks(4)
told.append(types())
at[0] = 9
pm.ticks()
told.append(types())
pm.put(base(timers={"remind": DUE}, nextDue=DUE["due"]))
def away():
    raise lost_event_store()
pm.feed = SimpleNamespace(newest=away, reached=lambda: at[0], running=lambda: True)
error = thrown(pm.ticks)
told.append(types())
return {"told": told, "error": repr(error)}
""")
    assert got == {"told": [[CHARGE], [CHARGE, REMIND], [CHARGE, REMIND]], "error": "None"}


# blueprint-test: R11-2.skip-loses-no-older-event
@both
def test_a_skip_loses_no_older_event_that_still_waits(target):
    with live_app(target, change=declared) as app:
        got = app.ask("""
boot()
ensure()
feed3()
away, runs = [True], []
def handle(event):
    runs.append(event.id)
    if event.id == "1" and away[0]:
        raise lost_event_store()
    if event.id == "2":
        raise RuntimeError("broken")
subscribe(handle=handle)
until_state("halted")
wait(100)
before = [runs.count("1"), position()]
wait(3700)
still = [runs.count("1"), position()]
code = ops("skip", "rows_1", "2").code
row = subscription_record()
told = {"same": before == still, "position": before[1] == row.get("position"), "skipped": row.get("skipped"), "code": code}
seconds = runs.count("2")
away[0] = False
until_cursor(3)
until_state("running")
until(lambda: not subscription_record().get("skipped"))
return told | {"three": "3" in runs, "again": runs.count("2") - seconds, "cursor": position(), "left": subscription_record().get("skipped"),
               "state": status()["state"]}
""")
    assert got == {"same": True, "position": True, "skipped": ["2"], "code": 0, "three": True, "again": 0, "cursor": 3, "left": [],
                   "state": "running"}


# blueprint-test: R11-2.skipped-event-survives-a-restart
@both
def test_a_skipped_event_is_passed_over_after_a_restart(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
ensure()
feed3()
coll("subscriptions").update_one({"_id": "rows_1"}, {"$set": {"skipped": ["2"]}})
runs = []
def key(event):
    if event.id == "2":
        raise RuntimeError("cannot be decoded")
    return event.subject
subscribe(key=key, handle=lambda event: runs.append(event.id))
until_cursor(3)
until(lambda: not subscription_record().get("skipped"))
return {"runs": sorted(runs), "cursor": position(), "left": subscription_record().get("skipped"), "state": status()["state"]}
""")
    assert got == {"runs": ["1", "3"], "cursor": 3, "left": [], "state": "running"}


# blueprint-test: R11-2.halt-behind-the-cursor-of-another-worker
@both
def test_no_halt_on_an_event_another_worker_has_passed(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
ensure()
feed3()
record_pauses()
runs = []
def handle(event):
    runs.append(event.id)
    if event.id == "1":
        if runs.count("1") == 3:
            coll("subscriptions").update_one({"_id": "rows_1"}, {"$set": {"position": 1}})
        raise RuntimeError("broken")
subscribe(handle=handle)
until_cursor(3)
wait(200)
return {"runs": sorted(runs), "cursor": position(), "state": status()["state"], "critical": len(logged("critical")),
        "warnings": len([line for line in logged("warning", "1") if "stored cursor" in line["message"]])}
""")
    assert got == {"runs": ["1", "1", "1", "2", "3"], "cursor": 3, "state": "running", "critical": 0, "warnings": 1}


# blueprint-test: R11-2.halt-without-a-record-is-not-lost
@both
def test_a_halt_that_finds_no_record_ends_the_feed(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
ensure()
feed3()
record_pauses()
def handle(event):
    if event.id == "2":
        coll("subscriptions").delete_one({"_id": "rows_1"})
        raise RuntimeError("broken")
subscribe(handle=handle)
return len(until(lambda: logged("ended")))
""")
    assert got == 1


# blueprint-test: R11-3.older-read-store-repeats-no-firing
@both
def test_an_instance_started_again_fires_its_timer_into_the_stored_event(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
started()
pm = LoanWatch()
start = store.head()
loan_opened("l1")
follow("loans_1")
pm.whole()
first = until(lambda: len(events("library.loan.borrower-reminded")) == 1)
until(lambda: pm.doc("l1") and not pm.doc("l1")["outbox"])
opened = next(e for e in events("library.loan.loan-opened"))
wait(300)
pm.rows.delete_one({"_id": "l1"})
again = {"id": opened["id"], "position": int(opened["id"]), "type": opened["type"], "time": "2026-01-01T00:00:00.000Z", "data": opened["data"]}
stored_loan("loan-renewed", "l1", remindAt=LATER["remindAt"], dueAt=LATER["dueAt"])
settled("pm_loan_watch_1")
pm.handle(again)
fired = until(lambda: "remind" not in (pm.doc("l1") or {"timers": {"remind": 1}})["timers"] and not pm.doc("l1")["outbox"])
wait(500)
return {"first": bool(first), "fired": bool(fired), "stored": len(events("library.loan.borrower-reminded"))}
""")
    assert got == {"first": True, "fired": True, "stored": 1}


# blueprint-test: R11-3.random-arming-id-stays-valid
@both
def test_the_timer_of_an_older_release_fires_once(target):
    with live_app(target, events=False) as app:
        got = app.ask(ALONE + """
pm.put(base(timers={"remind": {"armingId": "6f9619ff-8b86-4d01-b42d-00cf4fc964ff", "due": DUE["due"]}}, nextDue=DUE["due"]))
pm.ticks(3)
return {"sent": types(), "timers": pm.doc()["timers"]}
""")
    assert got == {"sent": [REMIND], "timers": {}}


# blueprint-test: R11-4.event-store-of-another-moment-ends-the-boot
@both
def test_the_worker_refuses_an_event_store_of_another_moment(target):
    for cursor in ({"position": 99}, {"position": 2, "last": {"id": "2", "hash": "f" * 64}}):
        with live_app(target) as app:
            app.ask("""
boot()
for n in range(3):
    append("test.row.a", f"/row/{n}")
started()
coll("subscriptions").update_one({"_id": "readers_1"}, {"$set": input})
""", cursor)
            worker = app.manage("worker", APP_ROLE="worker")
            assert worker.exit() == 78, worker.output()
            assert "the event store is not the one this read store has read" in worker.output()


# blueprint-test: R11-4.cursor-of-an-older-release-goes-on
@both
def test_a_cursor_without_its_last_event_goes_on(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
ensure("rows_1")
ensure("rows_2")
feed3()
hash_of = {n: store.hash_at(n) for n in (1, 3)}
coll("subscriptions").update_one({"_id": "rows_1"}, {"$set": {"position": 2}})
coll("subscriptions").update_one({"_id": "rows_2"}, {"$set": {"position": 2, "last": {"id": "1", "hash": hash_of[1]}}})
cursor.check_stores()
handled = {"rows_1": [], "rows_2": []}
for sid in handled:
    subscribe(sid, handle=lambda event, sid=sid: handled[sid].append(event.id))
told = []
for sid in handled:
    until_cursor(3, sid)
    told.append({"handled": handled[sid], "last": subscription_record(sid)["last"] == {"id": "3", "hash": hash_of[3]}})
return {"told": told, "hash": len(hash_of[3]) >= 64}
""")
    assert got == {"told": [{"handled": ["3"], "last": True}] * 2, "hash": True}


# blueprint-test: R12-3.worker-beside-a-busy-one-boots
@both
def test_a_worker_boots_beside_one_that_moves_its_cursor_without_a_pause(target):
    with live_app(target, change=declared) as app, ThreadPoolExecutor(1) as pool:
        app.ask("""
boot()
ensure()
feed3()
cursor.save("rows_1", 3, {"id": "3", "hash": store.hash_at(3)})
""")
        busy = pool.submit(app.ask, """
end = time.monotonic() + 100
while coll("test").find_one({"_id": "over"}) is None and time.monotonic() < end:
    append("test.row.a", "/row/1")
    at = store.newest()
    cursor.save("rows_1", at, {"id": str(at), "hash": store.hash_at(at)})
""")
        got = app.ask("""
cursor.IDS = ["rows_1"]
moving = bool(until(lambda: position() > 3))
failed, first = [], position()
# a read of the cursor that takes a while: a head from before it is an old one then
heal = on_mongo(lambda call: wait(10) if call.op == "find_one" and call.collection == "subscriptions" else None)
for _ in range(300):
    error = thrown(cursor.check_stores)
    if error is not None:
        failed.append(repr(error))
heal()
last = position()
more = bool(until(lambda: position() > last))
coll("test").insert_one({"_id": "over"})
return {"moving": moving, "failed": failed[:2], "moved": last - first > 100, "more": more}
""")
        busy.result()
    assert got == {"moving": True, "failed": [], "moved": True, "more": True}


# blueprint-test: R12-4.restarted-subscription-takes-no-page-of-another
@both
def test_a_subscription_that_starts_again_takes_no_page_that_is_under_way_for_another(target):
    with live_app(target, change=declared_two) as app:
        got = app.ask("""
boot()
ensure("rows_1")
ensure("rows_2")
for n in range(50):
    append("test.row.a", f"/row/{n}")
    append("test.row.b", f"/row/{n}")
record_pauses()
held, release, asked = threading.Event(), threading.Event(), []
if pg:
    real = store._after
    def page(position, types):
        asked.append(types)
        answer = real(position, types)
        if types == ["test.row.a"] and not held.is_set():
            held.set()
            release.wait(30)
        return answer
    store._after = page
else:
    real = store._lines
    async def lines(connection, path, body, *more, **named):
        mine = path == "/api/v2/data/observe-events" and reading == ["rows_1"] and not held.is_set()
        if path == "/api/v2/data/observe-events":
            asked.append(list(reading))
        async for message in real(connection, path, body, *more, **named):
            if mine and not held.is_set():
                held.set()
                await asyncio.to_thread(release.wait, 30)
            yield message
    store._lines = lines
handled, broken = {"rows_1": [], "rows_2": []}, [True]
def take(sid):
    def handle(event):
        if sid == "rows_2" and broken and len(handled[sid]) == 10:
            raise RuntimeError("broken")
        handled[sid].append(event.id)
    return handle
reading = ["rows_2"]
subscribe("rows_2", ("test.row.b",), lambda event: "one", take("rows_2"))
halted = until_state("halted", "rows_2")
at = position("rows_2")
reading = ["rows_1"]
subscribe("rows_1", ("test.row.a",), lambda event: "one", take("rows_1"))
waits = held.wait(15)
reading, broken, before = ["rows_2"], [], len(asked)
code = ops("retry", "rows_2").code
again = until_state("running", "rows_2")
wait(2500)
still = not release.is_set() and handled["rows_1"] == []
release.set()
ends = [settled(sid) for sid in handled]
stored = {sid: [e["id"] for e in events("test.row." + kind)] for sid, kind in (("rows_1", "a"), ("rows_2", "b"))}
return {"halted": halted, "below": at < store.head(), "waits": waits, "retry": code, "again": again, "still": still, "ends": ends,
        "missing": {sid: [one for one in stored[sid] if one not in handled[sid]] for sid in handled}, "in order": handled == stored,
        "count": [len(ids) for ids in stored.values()]}
""")
    assert got == {"halted": True, "below": True, "waits": True, "retry": 0, "again": True, "still": True, "ends": [True, True],
                   "missing": {"rows_1": [], "rows_2": []}, "in order": True, "count": [50, 50]}


# blueprint-test: R12-4.subscription-far-behind-loses-nothing
@both
def test_a_subscription_far_behind_another_one_handles_every_event(target):
    with live_app(target, change=declared_two) as app:
        got = app.ask("""
boot()
if not pg:  # EventSourcingDB counts from 0
    append("test.row.none", "/none/0")
for n in range(350):
    append("test.row.a", f"/row/{n}")
ensure("rows_1")
ensure("rows_2")
cursor.save("rows_1", 350)
cursor.save("rows_2", 0)
handled = {"rows_1": [], "rows_2": []}
def take(sid, ms):
    def handle(event):
        wait(ms)
        handled[sid].append(event.position)
    return handle
subscribe("rows_1", key=lambda event: "one", handle=take("rows_1", 0))
connected = until_state("running", "rows_1")
wait(500)
subscribe("rows_2", key=lambda event: "one", handle=take("rows_2", 5))
until(lambda: len(handled["rows_2"]) >= 20)
at = []
for n in range(50):
    append("test.row.a", f"/new/{n}")
    at.append(len(handled["rows_2"]))
ends = [until_cursor(400, sid, 30_000) for sid in handled]
wait(300)
return {"connected": connected, "behind": 20 <= at[0] and at[-1] < 350, "head": store.head(), "ends": ends, "handled": handled}
""")
    assert got == {"connected": True, "behind": True, "head": 400, "ends": [True, True],
                   "handled": {"rows_1": list(range(351, 401)), "rows_2": list(range(1, 401))}}


# blueprint-test: R11-4.restore-under-a-running-worker-halts
@both
def test_an_older_event_store_under_a_running_worker_halts_it(target):
    with live_app(target) as app, FreshEventSourcingDb() as other:
        got = app.ask("""
from proxy import Proxy
if not pg:
    host, port = os.environ["ESDB_URL"].removeprefix("http://").split(":")
    proxy = Proxy(host, int(port))
    os.environ["ESDB_URL"] = f"http://127.0.0.1:{proxy.port}"
boot()
ensure()
feed3()
record_pauses()
subscribe()
until_cursor(3)
until(lambda: (subscription_record().get("last") or {}).get("id") == "3")
if pg:
    import psycopg
    with psycopg.connect(store.conninfo(), autocommit=True) as sql:
        sql.execute("DELETE FROM eventstore WHERE id > 1")
        sql.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")
else:
    host, port = input.removeprefix("http://").split(":")
    proxy.target = (host, int(port))
    proxy.cut()
until_state("halted", ms=30_000)
return status() | {"cursor": position()}
""", other["ESDB_URL"])
    assert (got["state"], got["attempts"], got["event"], got["cursor"]) == ("halted", 3, {"id": "3", "type": "read-after"}, 3)
    assert "the event store is not the one this read store has read" in got["error"]


# blueprint-test: R11-9.event-without-the-correlation-field-is-passed-over
@both
def test_an_event_without_the_correlation_field_is_passed_over(target):
    with live_app(target) as app:
        got = app.ask(WATCH + """
nameless = base(_id="", state={"id": ""})
pm.put(nameless)
for data in ({}, {"id": None}, {"id": ""}):
    append("library.loan.loan-renewed", "/loan/x", {**data, **LATER})
loan_opened("l1")
pm.whole()
until(lambda: pm.doc("l1"))
settled("pm_loan_watch_1")
told = status("pm_loan_watch_1")
return {"state": told["state"], "attempts": told["attempts"], "warnings": len(logged("warning", "loan-renewed")), "l1": pm.doc("l1") is not None,
        "same": pm.doc("") == nameless}
""")
    assert got == {"state": "running", "attempts": 0, "warnings": 3, "l1": True, "same": True}


# blueprint-test: R11-13.skipped-start-is-no-start
@both
def test_an_instance_whose_start_was_skipped_waits_for_the_next_start(target):
    with live_app(target) as app:
        got = app.ask(WATCH + """
runs = pm.fails(3)
record_pauses()
loan_opened("l1")
pm.whole()
until(lambda: (pm.doc("l1") or {}).get("halted"))
event = pm.doc("l1")["halted"]["event"]["id"]
code = ops("skip-instance", "pm_loan_watch_1", "l1", event).code
stored_loan("loan-renewed", "l1", remindAt=DUE["due"], dueAt=LATER["dueAt"])
settled("pm_loan_watch_1")
wait(1500)
doc = pm.doc("l1")
between = {"timers": doc["timers"], "sent": len(sent), "outbox": doc["outbox"]}
stored_loan("loan-opened", "l1", copyId="c1", readerId="r1", **LATER)
until(lambda: pm.doc("l1")["timers"])
return {"runs": len(runs) >= 3, "code": code, "between": between, "armed": "remind" in pm.doc("l1")["timers"]}
""")
    assert got == {"runs": True, "code": 0, "between": {"timers": {}, "sent": 0, "outbox": []}, "armed": True}


# blueprint-test: R11-15.one-blocked-key-does-not-stop-the-feed
@both
def test_one_blocked_key_does_not_stop_the_others(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
ensure()
for n in range(40):
    append("test.row.a", "/row/first")
for n in range(30):
    append("test.row.a", f"/row/{n}")
go, lock, done, running, most = threading.Event(), threading.Lock(), [], [0], [0]
def handle(event):
    with lock:
        running[0] += 1
        most[0] = max(most[0], running[0])
    if event.subject == "/row/first":
        go.wait()
    else:
        wait(50)
    with lock:
        running[0] -= 1
        done.append(event.subject)
subscribe(handle=handle)
until(lambda: len(done) >= 30)
before = [len(done), done.count("/row/first")]
go.set()
until(lambda: len(done) >= 70)
return {"before": before, "after": len(done), "most": most[0] <= 16}
""")
    assert got == {"before": [30, 0], "after": 70, "most": True}


# blueprint-test: R11-16.window-ends-at-its-size
@pytest.mark.parametrize("case", ["many", "one"])
@both
def test_the_window_ends_at_its_size(target, case):
    with live_app(target) as app:
        got = app.ask("""
boot()
ensure()
count, sizes = (80, [1_048_576] * 80) if input == "many" else (4, [68_157_440, 0, 0, 0])
if pg:
    import psycopg
    with psycopg.connect(store.conninfo(), autocommit=True) as sql:
        for n, size in enumerate(sizes):
            append("test.row.a", f"/row/{n}", {"text": "x" * size})
else:
    # the store refuses an event above 64 KiB, and its client a longer line
    from eventsourcingdb.http_client import response
    response.MAX_LINE_BYTES = 1 << 30
    def event(n, size):
        return {"type": "event", "data": {"specversion": "1.0", "id": str(n), "source": "https://it", "subject": f"/row/{n}",
                "type": "test.row.a", "time": "2026-01-01T00:00:00.000000000Z", "datacontenttype": "application/json",
                "data": {"text": "x" * size}, "hash": "0", "predecessorhash": "0"}}
    def answer(wire):
        if wire.path != "/api/v2/data/observe-events":
            return wire.send(200, END)
        wire.open()
        for n, size in enumerate(sizes):
            wire.line(event(n, size))
        while True:
            wire.line({"type": "heartbeat", "data": {}})
            wait(1000)
    os.environ["ESDB_URL"] = stand_in(answer).url
go, done, entered = threading.Event(), [], threading.Event()
def handle(event):
    if event.subject == "/row/0":
        entered.set()
        go.wait()
    done.append(event.subject)
subscribe(handle=handle)
entered.wait(30)
if input == "many":
    until(lambda: len(done) >= 63, 40_000)
wait(2000)
before = len(done)
go.set()
until(lambda: len(done) >= count, 60_000)
return {"before": before, "after": len(done)}
""", case)
    assert got == ({"before": 63, "after": 80} if case == "many" else {"before": 0, "after": 4})


# blueprint-test: R11-10.stream-that-opens-and-fails-goes-on-counting
@on_esdb
def test_a_stream_that_opens_and_ends_goes_on_counting(target):
    with live_app(target, events=False) as app:
        got = app.ask("""
def answer(wire):
    if wire.path != "/api/v2/data/observe-events":
        return wire.send(200, END)
    wire.open()
    wait(20)
    wire.close()
os.environ["ESDB_URL"] = stand_in(answer).url
ensure()
pauses, seen = record_pauses(), []
subscribe()
while len(pauses) < 8:
    told = status()
    if told["state"] != "running":
        seen.append((told["state"], told["attempts"], told["since"]))
    wait(2)
return {"pauses": pauses[:8], "seen": len(set(seen)), "state": seen[0][:2]}
""")
    assert got == {"pauses": [500, 1000, 2000, 4000, 8000, 16000, 30000, 30000], "seen": 1, "state": ["retrying", 0]}


# blueprint-test: R11-5.silent-connections-are-replaced
@on_postgres
def test_connections_that_went_silent_are_replaced(target):
    with live_app(target) as app:
        got = app.ask("""
from proxy import Proxy
proxy = Proxy(os.environ["DB_HOST"], int(os.environ["DB_PORT"]))
real_port, os.environ["DB_PORT"] = os.environ["DB_PORT"], str(proxy.port)
boot()
ensure()
handled, states = [], set()
subscribe(handle=lambda event: handled.append(event.id))
together(*[lambda n=n: append("test.row.a", f"/row/{n}") for n in range(8)])
until_cursor(store.head())
proxy.silence()
start, before = time.monotonic(), len(handled)
code = 'from kit import *; append("test.row.a", "/row/late")'
other = subprocess.run([sys.executable, "-c", "import django; django.setup()\\n" + code], env={**os.environ, "DB_PORT": real_port}, capture_output=True, text=True)
while len(handled) == before and time.monotonic() - start < 40:
    states.add(status()["state"])
    wait(50)
return {"other": other.returncode, "handled": len(handled) - before, "in time": time.monotonic() - start < 20, "halted": "halted" in states}
""")
    assert got == {"other": 0, "handled": 1, "in time": True, "halted": False}


# blueprint-test: R11-5.read-only-server-is-left
@on_postgres
def test_a_server_that_takes_no_writes_is_left(target):
    with live_app(target) as app:
        got = app.ask("""
import psycopg
boot()
append("test.row.a", "/row/first")
admin = psycopg.connect(store.conninfo(), autocommit=True)
admin.execute("SET default_transaction_read_only = off")
name = os.environ["DB_NAME"]
admin.execute(f'ALTER DATABASE "{name}" SET default_transaction_read_only = on')
admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")
refused = [thrown(lambda n=n: append("test.row.a", f"/row/r{n}")) for n in range(4)]
admin.execute(f'ALTER DATABASE "{name}" RESET default_transaction_read_only')
after = [thrown(lambda n=n: append("test.row.a", f"/row/a{n}")) for n in range(3)]
return {"refused": [rule.classify(e) if e else None for e in refused], "after": [e is None for e in after[1:]]}
""")
    assert got == {"refused": ["transient"] * 4, "after": [True, True]}


# blueprint-test: R11-8.other-isolation-default-of-the-database
@on_postgres
def test_another_default_isolation_of_the_database_changes_nothing(target):
    body = """
from shared.store import is_subject_pristine
passed = 0
for n in range(150):
    append("test.row.a", f"/own/{input}/{n}")
    error = thrown(lambda: append("test.row.a", f"/shared/{n}", {}, [is_subject_pristine(f"/shared/{n}")]))
    passed += error is None
return passed
"""
    with live_app(target) as app:
        app.ask("""
import psycopg
boot()
with psycopg.connect(store.conninfo(), autocommit=True) as sql:
    sql.execute(f'ALTER DATABASE "{os.environ["DB_NAME"]}" SET default_transaction_isolation = "repeatable read"')
""")
        with ThreadPoolExecutor(2) as pool:
            passed = list(pool.map(lambda who: app.ask(body, who), ("a", "b")))
        stored = app.ask('return [sum(e["subject"].startswith("/shared/") for e in events()), ops("verify").code]')
    assert (sum(passed), stored) == (150, [150, 0])


# blueprint-test: R11-21.feed-page-ends-at-its-size
@on_postgres
def test_a_page_of_the_feed_ends_at_its_size(target):
    with live_app(target) as app:
        got = app.ask("""
import psycopg
boot()
for n, mib in enumerate((9, 5, 5, 5, 0)):
    append("test.row.a", f"/row/{n}", {"text": "x" * (mib * 1_048_576), "mark": 0})
sql = psycopg.connect(store.conninfo(), autocommit=True)
seen = []
async def read():
    async for item in store.observe(None, frozenset(["test.row.a"])):
        if getattr(item, "event", None) is None:
            continue
        seen.append([item.position, len(item.event.data["text"]) // 1_048_576, item.event.data["mark"]])
        sql.execute("UPDATE eventstore SET payload = jsonb_set(payload, '{mark}', %s::jsonb) WHERE id > %s", (str(item.position), item.position))
        if len(seen) == 5:
            return
asyncio.run(read())
return seen
""")
    # the mark is the position of the last event that was handed over before the page was read
    assert got == [[1, 9, 0], [2, 5, 1], [3, 5, 1], [4, 5, 3], [5, 0, 3]]


# blueprint-test: R11-6.memory-does-not-grow-with-the-events
@full
@both
def test_the_memory_does_not_grow_with_the_events(target):
    with live_app(target) as app:
        grown = app.ask("""
import gc
import tracemalloc
import telemetry
boot()
ensure()
done = []
subscribe(handle=lambda event: done.append(1))
def stored(count):
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(lambda n: append("test.row.a", f"/row/{n}", {"text": "x" * 8192}), range(count)))
    until(lambda: len(done) >= total[0], 100_000)
    settled("rows_1")
    wait(500)
    telemetry._exported.clear()  # the kit keeps the span of every append, an app does not
    gc.collect()
    return tracemalloc.get_traced_memory()[0]
tracemalloc.start()
logging.getLogger().setLevel(logging.WARNING)
total = [1000]
first = stored(1000)
total[0] = 5000
return (stored(4000) - first) / 1_048_576
""")
    assert grown < 8


# blueprint-test: R11-1.restored-event-store-fires-no-timer
@both
def test_no_timer_fires_into_an_event_store_that_went_back(target):
    with live_app(target, events=False) as app:
        got = app.ask(ALONE + """
pm.put(base(timers={"remind": DUE}, nextDue=DUE["due"]))
newest, running, told = [1], [True], []
pm.feed = SimpleNamespace(newest=lambda: newest[0], reached=lambda: 7, running=lambda: running[0])
for newest[0], running[0] in ((1, True), (None, True), (7, False), (7, True)):
    for _ in range(4):
        advance(60_000)
        pm.ticks()
    told.append(types())
return told
""")
        runs = app.ask("""
ensure()
registry, told = cursor.REGISTRY, []
registry.register("rows_1")
told.append(registry.runs("rows_1"))
registry.retrying("rows_1", ("1", "a"), "away", 0)
told.append(registry.runs("rows_1"))
registry.passed("rows_1", ("1", "a"))
told.append(registry.runs("rows_1"))
registry.halt("rows_1", ("2", "a"), "broken", 3)
told.append(registry.runs("rows_1"))
return told
""")
    assert got == [[], [], [], ["library.loan.remind-borrower"]]
    assert runs == [True, False, True, False]


# blueprint-test: R11-1.event-between-the-two-reads-is-no-restore
@both
def test_an_event_handled_while_the_newest_one_is_read_is_no_restore(target):
    with live_app(target, events=False) as app:
        got = app.ask(ALONE + """
pm.put(base(timers={"remind": DUE}, nextDue=DUE["due"]))
at = [7]
def newest():
    at[0] = 8
    return 7
pm.feed = SimpleNamespace(newest=newest, reached=lambda: at[0], running=lambda: True)
pm.ticks(2)
return types()
""")
    assert got == ["library.loan.remind-borrower"]


# blueprint-test: R11-13.null-position-is-an-older-record
@both
def test_a_record_without_a_position_is_one_of_an_older_release(target):
    with live_app(target) as app:
        got = app.ask(WATCH + """
pm.rows.insert_many([{"_id": "a", "state": {"id": "a"}}, {"_id": "b", "state": {"id": "b"}, "position": None},
                     {"_id": "c", "state": {"id": "c"}, "position": -1}])
for one in "abc":
    stored_loan("loan-renewed", one, **LATER)
pm.whole()
settled("pm_loan_watch_1")
at = {e["data"]["id"]: int(e["id"]) for e in events("library.loan.loan-renewed")}
docs = {one: pm.doc(one) for one in "abc"}
return {one: ["remind" in (doc.get("timers") or {}), doc.get("position") == at[one]] for one, doc in docs.items()}
""")
    assert got == {"a": [True, True], "b": [True, True], "c": [False, False]}


# blueprint-test: R11-13.timer-keeps-a-missing-position
@both
def test_a_timer_that_fires_leaves_a_missing_position_missing(target):
    with live_app(target) as app:
        got = app.ask(WATCH + """
for one in "ab":
    pm.put({**base(timers={"remind": DUE}, nextDue=DUE["due"]), "_id": one, "state": {"id": one}, "position": None})
pm.rows.update_one({"_id": "a"}, {"$unset": {"position": ""}})
pm.ticks(3)
fired = [[c["data"]["id"], c["type"]] for c in sorted(sent, key=lambda c: c["data"]["id"])]
kept = [pm.doc("a").get("position", "missing"), pm.doc("b").get("position", "missing")]
for one in "ab":
    stored_loan("loan-renewed", one, **LATER)
pm.whole()
settled("pm_loan_watch_1")
at = {e["data"]["id"]: int(e["id"]) for e in events("library.loan.loan-renewed")}
return {"fired": fired, "kept": kept, "after": [[pm.doc(one)["timers"].get("remind", {}).get("due"), pm.doc(one)["position"] == at[one]] for one in "ab"]}
""")
    assert got == {"fired": [[one, "library.loan.remind-borrower"] for one in "ab"], "kept": ["missing", None],
                   "after": [["2099-01-01T00:00:00.000Z", True]] * 2}


OWN = """
import psycopg
from psycopg.conninfo import make_conninfo
mine = make_conninfo(store.conninfo(), application_name="the test", options="")
sql = psycopg.connect(mine, autocommit=True)
def sessions(of="TRUE"):
    return sql.execute(f"SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND application_name <> 'the test' AND {of}").fetchone()[0]
WAITS = "wait_event_type = 'Lock'"
def locked():
    held = psycopg.connect(mine)
    held.execute("LOCK TABLE eventstore IN ACCESS EXCLUSIVE MODE")
    return held
"""


# blueprint-test: R11-5.server-ends-what-was-given-up
@on_postgres
def test_the_server_ends_what_the_app_has_given_up(target):
    with live_app(target) as app:
        got = app.ask("boot()\n" + OWN + """
held = locked()
def timed(call):
    start = time.monotonic()
    error = thrown(call)
    return rule.classify(error), time.monotonic() - start
(read, read_took), (write, write_took) = together(lambda: timed(lambda: store.load("/row/1")), lambda: timed(lambda: append("test.row.a", "/row/1")))
ended = until(lambda: sessions(WAITS) == 0, 10_000)
held.rollback()
wait(5000)
left = len(events())
return {"kinds": [read, write], "load": 9.9 <= read_took < 19, "append": 19.9 <= write_took < 35, "ended": bool(ended), "stored": left,
        "next": thrown(lambda: append("test.row.a", "/row/2")) is None}
""")
    assert got == {"kinds": ["transient", "transient"], "load": True, "append": True, "ended": True, "stored": 0, "next": True}


# blueprint-test: R11-5.replaced-connections-do-not-pile-up
@on_postgres
def test_replaced_connections_do_not_pile_up_on_the_server(target):
    with live_app(target) as app:
        got = app.ask("boot()\n" + OWN + """
from proxy import Proxy
append("test.row.a", "/row/1")
proxy = Proxy(os.environ["DB_HOST"], int(os.environ["DB_PORT"]))
os.environ["DB_PORT"] = str(proxy.port)
store.let_go()
loads, stop = [0], threading.Event()
def caller():
    while not stop.is_set():
        if thrown(lambda: store.load("/row/1")) is None:
            loads[0] += 1
threads = [threading.Thread(target=caller, daemon=True) for _ in range(60)]
for thread in threads:
    thread.start()
until(lambda: loads[0] > 200)
back = []
for _ in range(5):
    proxy.silence()
    wait(300)
    before = loads[0]
    back.append(bool(until(lambda: loads[0] > before, 30_000)))
proxy.sever()
stop.set()
wait(30_000)
return {"back": back, "sessions": sessions() <= 10}
""")
    assert got == {"back": [True] * 5, "sessions": True}


# blueprint-test: R11-5.long-schema-change-is-completed
@full
@on_postgres
def test_a_schema_change_that_takes_longer_than_the_app_waits_is_completed(target):
    with live_app(target) as app:
        app.ask("boot()\nfeed3()\n" + OWN + """
sql.execute("DROP INDEX eventstore_type_id")
sql.execute("CREATE FUNCTION slow() RETURNS event_trigger LANGUAGE plpgsql AS 'BEGIN PERFORM pg_sleep(25); END'")
sql.execute("CREATE EVENT TRIGGER slow ON ddl_command_end WHEN TAG IN ('CREATE INDEX') EXECUTE FUNCTION slow()")
""")
        worker = app.manage("worker", APP_ROLE="worker")
        up = app.ask(OWN + """
found = lambda: sql.execute("SELECT count(*) FROM pg_indexes WHERE indexname = 'eventstore_type_id'").fetchone()[0]
return [bool(until(lambda: os.path.exists(os.environ["OPS_HEARTBEAT"]), 110_000)), found()]
""")
        assert (up, worker.child.poll()) == ([True, 1], None), worker.output()


# blueprint-test: R11-20.too-large-event-of-a-reaction-counts
@on_esdb
def test_an_event_of_a_reaction_that_is_too_large_counts(target):
    with live_app(target, change=declared) as app:
        got = app.ask("""
boot()
ensure()
feed3()
record_pauses()
handled = []
def handle(event):
    if event.id == "2":
        append("test.row.b", "/big/1", {"text": "x" * 100_000})
    handled.append(event.id)
subscribe(handle=handle)
until_state("halted")
told = status()
code = ops("skip", "rows_1", "2").code
until_cursor(3)
return {"state": told["state"], "event": told["event"]["id"], "attempts": told["attempts"], "why": "event is too large" in told["error"],
        "skip": code, "handled": sorted(set(handled)), "after": status()["state"]}
""")
    assert got == {"state": "halted", "event": "2", "attempts": 3, "why": True, "skip": 0, "handled": ["1", "3"], "after": "running"}
