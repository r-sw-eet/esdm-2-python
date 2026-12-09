"""The process engine of a generated app on a real read store, with the process manager loan-watch of the library."""

from __future__ import annotations

import datetime as dt
import functools

from live import both
from live import live_app as _live_app

live_app = functools.partial(_live_app, events=False)

REMIND = "library.loan.remind-borrower"
LATE = "2099-02-01T00:00:00.000Z"
COUNTS = """
counts = lambda doc: [name for name in ("stepFailures", "failingStep", "failures") if name in doc]
ids = lambda doc: [entry["id"] for entry in doc["outbox"]]
class Later(Exception):
    transient = True
def later(entry):
    raise Later("later")
def broken(entry):
    raise RuntimeError("broken")
pm = LoanWatch()
"""


# blueprint-test: R3-2.failed-first-event-zero-is-applied-on-retry
@both
def test_event_0_is_applied_when_its_step_failed_once_before(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
runs = pm.fails(1)
pm.handle(OPENED(0))
doc = pm.doc()
return {"runs": len(runs), "position": doc["position"], "deadline": doc["state"]["deadline"], "counts": counts(doc)}
""")
    assert got == {"runs": 2, "position": 0, "deadline": LATE, "counts": []}


# blueprint-test: R3-2.halted-first-event-zero-keeps-no-position
@both
def test_event_0_that_halts_its_instance_is_applied_after_retry_instance(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
pm.fails(3)
pm.handle(OPENED(0))
halted = pm.doc()
code = ops("retry-instance", "pm_loan_watch_1", "l1").code
pm.ticks(2)
doc = pm.doc()
return {"before": [halted["position"], halted["halted"]["attempts"]], "code": code, "position": doc["position"],
        "deadline": doc["state"]["deadline"], "halted": doc["halted"], "parked": "parked" in doc, "inbox": pm.waiting()}
""")
    assert got == {"before": [-1, 3], "code": 0, "position": 0, "deadline": LATE, "halted": None, "parked": False, "inbox": []}


# blueprint-test: R3-2.missing-position-reads-as-minus-one
@both
def test_a_record_without_a_position_takes_event_0(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
doc = base()
del doc["position"]
pm.put(doc)
pm.handle(RENEWED(0))
after = pm.doc()
return {"position": after["position"], "armed": isinstance(after["timers"]["remind"]["armingId"], str)}
""")
    assert got == {"position": 0, "armed": True}


# blueprint-test: R3-10.halted-false-is-live
@both
def test_an_instance_stored_with_halted_false_is_live(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
sent = pm.sends()
pm.put(base(_id="owes", halted=False, outbox=[CHARGE]))
pm.put(base(_id="idle", halted=False))
listed = pm.halted()
pm.ticks()
pm.handle(RENEWED(9, id="idle"))
idle = pm.doc("idle")
return {"listed": listed, "sent": [c["type"] for c in sent], "position": idle["position"], "parked": "parked" in idle}
""")
    assert got == {"listed": [], "sent": ["library.fine.charge-fine"], "position": 9, "parked": False}


# blueprint-test: R3-10.older-halt-shapes-are-halts
@both
def test_a_halt_stored_as_true_or_as_a_text_is_a_halt(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
sent, every = pm.sends(), []
for halted in (True, "boom"):
    pm.put(base(halted=halted, outbox=[CHARGE]))
    every.append([{k: one[k] for k in ("command", "attempts", "error")} for one in pm.halted()])
    pm.ticks()
return {"all": every, "sent": len(sent)}
""")
    listed = {"command": {"id": "loan-watch:l1:1:0", "type": "charge-fine"}, "attempts": 3}
    assert got == {"all": [[{**listed, "error": "unknown"}], [{**listed, "error": "boom"}]], "sent": 0}


TIMER_HALT = """
timer_halt = base(timers={"remind": DUE, "overdue": {"armingId": "a2", "due": LATER["dueAt"]}}, nextDue=DUE["due"],
                  halted={**HALT, "event": {"id": "a1", "type": "timer:remind"}}, stepFailures=3, failingStep="timer:remind:a1")
"""


# blueprint-test: R3-11.skip-of-a-timer-halt-drops-the-arming
@both
def test_skip_instance_on_a_halted_timer_drops_its_arming(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + TIMER_HALT + """
sent = pm.sends()
pm.put(timer_halt)
code = ops("skip-instance", "pm_loan_watch_1", "l1", "a1").code
pm.ticks()
doc = pm.doc()
return {"code": code, "counts": counts(doc), "sent": len(sent), **{k: doc[k] for k in ("timers", "nextDue", "halted", "outbox")}}
""")
    assert got == {"code": 0, "timers": {"overdue": {"armingId": "a2", "due": LATE}}, "nextDue": LATE, "halted": None, "outbox": [],
                   "sent": 0, "counts": []}


# blueprint-test: R3-11.skip-keeps-a-newer-arming
@both
def test_skip_instance_keeps_an_arming_that_is_newer_than_the_halted_one(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + TIMER_HALT + """
timer_halt["timers"]["remind"]["armingId"] = "a9"
pm.put(timer_halt)
code = ops("skip-instance", "pm_loan_watch_1", "l1", "a1").code
doc = pm.doc()
return {"code": code, "halted": doc["halted"], "counts": counts(doc), "arming": doc["timers"]["remind"]["armingId"]}
""")
    assert got == {"code": 0, "halted": None, "counts": [], "arming": "a9"}


# blueprint-test: R3-11.timer-step-halts-naming-its-arming
@both
def test_a_timer_step_that_always_fails_halts_after_three_runs_and_names_its_arming(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
runs = pm.fails(99, on="timer")
pm.put(base(timers={"remind": DUE}, nextDue=DUE["due"]))
pm.ticks(6)
doc = pm.doc()
return {"runs": len(runs), **{k: doc["halted"][k] for k in ("event", "command", "attempts")}, "failingStep": doc["failingStep"],
        "stepFailures": doc["stepFailures"]}
""")
    assert got == {"runs": 3, "event": {"id": "a1", "type": "timer:remind"}, "command": None, "attempts": 3,
                   "failingStep": "timer:remind:a1", "stepFailures": 3}


# blueprint-test: R3-12.another-step-starts-at-one
@both
def test_the_failures_of_another_step_do_not_count_on_this_one(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
runs, halts = pm.fails(2), []
def see(call):
    if call.op == "update_one" and call.args[1].get("$set", {}).get("halted"):
        halts.append(1)
on_mongo(see)
pm.put(base(stepFailures=2, failingStep="timer:remind:a1"))
pm.handle(RENEWED(7))
doc = pm.doc()
return {"runs": len(runs), "halts": len(halts), "halted": doc["halted"], "position": doc["position"], "counts": counts(doc)}
""")
    assert got == {"runs": 3, "halts": 0, "halted": None, "position": 7, "counts": []}


STEP = COUNTS + """
from shared import process_manager as core
step_of = lambda doc, event: core.on_event(pm.definition, core.stored(pm.definition, doc), event)
commit_event = lambda step, at: pm.engine.commit(step, core.CommitGuard("event", at))
firing = lambda doc: core.on_timer(pm.definition, core.stored(pm.definition, doc), "remind", doc["timers"]["remind"]["armingId"])
commit_timer = lambda step, doc: pm.engine.commit(
    step, core.CommitGuard("timer", doc.get("position", -1), "remind", doc["timers"]["remind"]["armingId"]))
"""


# blueprint-test: R6-1.stale-step-keeps-queued-command
@both
def test_a_step_computed_before_another_commit_keeps_the_command_that_one_queued(target):
    with live_app(target) as app:
        got = app.ask(STEP + """
pm.put(base(position=10))
a, b = step_of(pm.doc(), OVERDUE(11)), step_of(pm.doc(), RENEWED(12))
applied = [commit_event(a, 11), commit_event(b, 12)]
after = pm.doc()
return {"applied": applied, "position": after["position"], "outbox": ids(after)}
""")
    assert got == {"applied": [True, True], "position": 12, "outbox": ["loan-watch:l1:11:0"]}


# blueprint-test: R6-1.stale-step-resends-nothing
@both
def test_a_step_computed_before_a_command_was_sent_does_not_queue_it_again(target):
    with live_app(target) as app:
        got = app.ask(STEP + """
sent = pm.sends()
pm.put(base(outbox=[CHARGE]))
step = step_of(pm.doc(), RENEWED(13))
pm.dispatch()
applied = commit_event(step, 13)
after = pm.doc()
return {"sent": len(sent), "applied": applied, "position": after["position"], "outbox": after["outbox"]}
""")
    assert got == {"sent": 1, "applied": True, "position": 13, "outbox": []}


# blueprint-test: R6-1.applied-step-is-refused
@both
def test_a_step_for_an_event_behind_the_record_misses_and_changes_nothing(target):
    with live_app(target) as app:
        got = app.ask(STEP + """
step = step_of(base(position=10), OVERDUE(12))
pm.put(base(position=13))
before = pm.doc()
return {"applied": commit_event(step, 12), "same": pm.doc() == before}
""")
    assert got == {"applied": False, "same": True}


# blueprint-test: R6-1.stale-timer-step-fires-nothing
@both
def test_a_timer_step_computed_before_an_event_commit_misses(target):
    with live_app(target) as app:
        got = app.ask(STEP + """
pm.put(base(position=10, timers={"remind": DUE}))
doc = pm.doc()
timer = firing(doc)
event = commit_event(step_of(doc, HELD(11)), 11)
fired = commit_timer(timer, doc)
after = pm.doc()
return {"event": event, "fired": fired, "position": after["position"], "heldFor": after["state"]["heldFor"],
        "arming": after["timers"]["remind"]["armingId"], "outbox": after["outbox"]}
""")
    assert got == {"event": True, "fired": False, "position": 11, "heldFor": "r2", "arming": "a1", "outbox": []}


# blueprint-test: R6-2a.event-on-a-halted-instance-is-parked
@both
def test_an_event_whose_instance_halts_between_read_and_commit_is_parked(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
pm.put(base())
commits = []
def see(call):
    if call.op == "update_one" and call.args[1].get("$set", {}).get("position") == 2:
        commits.append(1)
        if len(commits) == 1:
            pm.put(base(halted=HALT))
on_mongo(see)
pm.handle(RENEWED(2))
after = pm.doc()
return {"commits": len(commits), "position": after["position"], "halted": after["halted"] == HALT, "parked": after["parked"],
        "inbox": list(pm.inbox.find()) == [{"_id": "l1:2", "instance": "l1", "position": 2, "event": RENEWED(2)}]}
""")
    assert got == {"commits": 1, "position": 1, "halted": True, "parked": True, "inbox": True}


# blueprint-test: R6-2a.timer-on-a-halted-instance-fires-nothing
@both
def test_a_due_timer_whose_instance_halts_between_read_and_commit_fires_nothing(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
doc = base(timers={"remind": DUE}, nextDue=DUE["due"])
pm.put(doc)
commits = []
def see(call):
    if call.op == "update_one" and "timers.remind.armingId" in call.args[0]:
        commits.append(1)
        if len(commits) == 1:
            pm.put({**doc, "halted": HALT})
on_mongo(see)
pm.ticks()
after = pm.doc()
return {"commits": len(commits), "outbox": after["outbox"], "arming": after["timers"]["remind"]["armingId"], "halt": after["halted"] == HALT}
""")
    assert got == {"commits": 1, "outbox": [], "arming": "a1", "halt": True}


# blueprint-test: R6-2b.two-workers-fire-one-arming-once
@both
def test_two_workers_that_fire_one_arming_queue_its_command_once(target):
    with live_app(target) as app:
        got = app.ask(STEP + """
pm.put(base(timers={"remind": DUE}))
a, b = pm.doc(), pm.doc()
steps = [firing(a), firing(b)]
applied = [commit_timer(steps[0], a), commit_timer(steps[1], b)]
return {"applied": applied, "outbox": ids(pm.doc())}
""")
    assert got == {"applied": [True, False], "outbox": ["loan-watch:l1:a1:0"]}


# blueprint-test: R6-2c.lost-races-end-transient
@both
def test_sixteen_lost_commits_end_as_a_transient_failure_that_counts_nowhere(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
pm.put(base())
commits = []
def see(call):
    if call.op == "update_one" and call.args[1].get("$set", {}).get("position") == 2:
        commits.append(1)
        return Instead(SimpleNamespace(matched_count=0, upserted_id=None))
on_mongo(see)
error = thrown(lambda: pm.handle(RENEWED(2)))
after = pm.doc()
return {"commits": len(commits), "kind": error and rule.classify(error), "counts": counts(after), "halted": after["halted"],
        "position": after["position"]}
""")
    assert got == {"commits": 16, "kind": "transient", "counts": [], "halted": None, "position": 1}


# blueprint-test: R6-2d.new-record-has-halted-and-outbox
@both
def test_a_new_record_has_halted_and_outbox_as_fields(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
pm.handle(OPENED(1))
return {k: pm.doc()[k] for k in ("halted", "outbox", "position")}
""")
    assert got == {"halted": None, "outbox": [], "position": 1}


# blueprint-test: R6-2e.legacy-halted-false-stays-as-stored
@both
def test_a_step_leaves_halted_false_as_it_is_stored(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
pm.put(base(halted=False))
pm.handle(RENEWED(2))
return {k: pm.doc()[k] for k in ("position", "halted")}
""")
    assert got == {"position": 2, "halted": False}


# blueprint-test: R6-2e.revived-instance-keeps-unsent-commands
@both
def test_an_instance_that_starts_again_keeps_the_command_it_still_owes(target):
    with live_app(target) as app:
        got = app.ask(STEP + """
pm.put(base(retired=True, retiredAt=1, outbox=[CHARGE], failures=2))
applied = commit_event(step_of(pm.doc(), OPENED(2)), 2)
doc = pm.doc()
return {"applied": applied, "outbox": doc["outbox"] == [CHARGE], **{k: doc[k] for k in ("position", "retired", "failures")}}
""")
    assert got == {"applied": True, "position": 2, "retired": False, "outbox": True, "failures": 2}


# blueprint-test: R6-2f.timer-fires-on-record-without-position
@both
def test_a_due_timer_of_a_record_without_a_position_fires_once(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
pm.sends(later)
doc = base(timers={"remind": DUE}, nextDue=DUE["due"])
del doc["position"]
pm.put(doc)
seen = []
for _ in range(2):
    pm.ticks()
    seen.append(ids(pm.doc()))
return seen
""")
    assert got == [["loan-watch:l1:a1:0"]] * 2


# blueprint-test: R6-3.failed-send-keeps-a-queued-command
@both
def test_a_counted_send_keeps_the_command_that_was_queued_meanwhile(target):
    with live_app(target) as app:
        got = app.ask(STEP + """
def queue_and_fail(entry):
    commit_event(step_of(pm.doc(), OVERDUE(13)), 13)
    raise RuntimeError("broken")
pm.sends(queue_and_fail)
pm.put(base(outbox=[CHARGE]))
pm.dispatch()
doc = pm.doc()
return {"outbox": ids(doc), "failures": doc["failures"], "position": doc["position"]}
""")
    assert got == {"outbox": ["loan-watch:l1:1:0", "loan-watch:l1:13:0"], "failures": 1, "position": 13}


# blueprint-test: R6-3.park-and-repair-keep-each-other
@both
def test_a_park_and_a_retry_instance_at_once_keep_each_other(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
seen = []
def look():
    doc = pm.doc()
    seen.append({"halted": doc["halted"], "parked": doc.get("parked"), "inbox": pm.waiting()})
    pm.inbox.delete_many({})
def once(matches, act):
    left = [1]
    def see(call):
        if left and call.op == "update_one" and matches(call):
            left.pop()
            act()
    return on_mongo(see)
pm.put(base(halted=HALT))
end = once(lambda call: call.collection == "pm_loan_watch_inbox", lambda: pm.engine.retry_instance("l1"))
pm.handle(RENEWED(12))
end()
look()
pm.put(base(halted=HALT))
end = once(lambda call: call.args[1].get("$set", {}).get("halted", 1) is None, lambda: pm.handle(RENEWED(12)))
pm.engine.retry_instance("l1")
end()
look()
return seen
""")
    assert got == [{"halted": None, "parked": True, "inbox": ["l1:12"]}] * 2


# blueprint-test: R6-3.drain-keeps-a-late-park
@both
def test_an_event_parked_while_the_inbox_drains_empty_is_still_drained(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
pm.put(base(parked=True))
late = []
def see(call):
    if not late and call.op == "update_one" and "parked" in call.args[1].get("$unset", {}):
        late.append(1)
        pm.engine.park("l1", RENEWED(2))
on_mongo(see)
pm.ticks(4)
after = pm.doc()
return {"late": len(late), "position": after["position"], "inbox": pm.waiting(), "parked": "parked" in after}
""")
    assert got == {"late": 1, "position": 2, "inbox": [], "parked": False}


# blueprint-test: R6-3.step-forgives-only-its-own-count
@both
def test_a_step_that_goes_through_clears_its_own_count_only(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
seen = []
for counted in ({"stepFailures": 2, "failingStep": "timer:remind:a1"}, {"stepFailures": 1, "failingStep": "event:2"}):
    pm.put(base(**counted))
    pm.handle(RENEWED(2))
    doc = pm.doc()
    seen.append([doc["position"], doc.get("stepFailures"), doc.get("failingStep")])
return seen
""")
    assert got == [[2, 2, "timer:remind:a1"], [2, None, None]]


# blueprint-test: R6-3.failed-step-keeps-a-queued-command
@both
def test_a_counted_step_keeps_the_command_another_writer_queued(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
between = []
def once(real, *args):
    if not between:
        between.append(None)
        pm.rows.update_one({"_id": "l1"}, {"$push": {"outbox": CHARGE}})
        raise RuntimeError("once")
    return real(*args)
pm.steps(on_event=once)
def see(call):
    if call.op == "update_one" and call.args[1].get("$set", {}).get("position") == 2:
        doc = pm.doc()
        between[0] = {"stepFailures": doc["stepFailures"], "outbox": ids(doc)}
on_mongo(see)
pm.put(base())
pm.sends(later)
pm.handle(RENEWED(2))
after = pm.doc()
return {"between": between[0], "position": after["position"], "counts": counts(after), "outbox": after["outbox"] == [CHARGE]}
""")
    assert got == {"between": {"stepFailures": 1, "outbox": ["loan-watch:l1:1:0"]}, "position": 2, "counts": [], "outbox": True}


# blueprint-test: R6-3.no-lane-writes-the-whole-record
@both
def test_no_lane_drops_a_field_it_does_not_know(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
seen, answer = {}, [later]
def look(name):
    seen[name] = pm.doc().get("probe")
sent = pm.sends(lambda entry: answer[0](entry))
pm.put(base(outbox=[CHARGE], probe=1, timers={"remind": DUE}, nextDue=DUE["due"]))
pm.handle(HELD(2))
look("event")
until(lambda: sent)
pm.quiet()
answer[0] = broken
advance(60_000)
pm.dispatch()
look("counted send")
failures = pm.doc()["failures"]
advance(60_000)
answer[0] = lambda entry: None
pm.dispatch()
look("sent")
left = len(pm.doc()["outbox"])
pm.ticks()
until(lambda: not pm.doc()["outbox"] and "remind" not in pm.doc()["timers"])
look("timer")
pm.fails(1)
pm.handle(HELD(3))
look("counted step")
def halt(error):
    pm.engine._halt("l1", {"error": error, "command": None, "event": {"id": "9", "type": "t"}, "attempts": 3})
halt("first")
look("halt")
first = pm.doc()
halt("second")
look("second halt")
same = pm.doc() == first
pm.engine.retry_instance("l1")
look("retry")
return {"seen": seen, "failures": failures, "left": left, "same": same, "charged": sum(1 for c in sent if c["id"] == CHARGE["id"])}
""")
    assert got == {"seen": dict.fromkeys(("event", "counted send", "sent", "timer", "counted step", "halt", "second halt", "retry"), 1),
                   "failures": 1, "left": 0, "same": True, "charged": 3}


# blueprint-test: R6-3.skip-removes-only-the-named-command
@both
def test_skip_instance_removes_the_named_command_and_no_other(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
x, y = {**CHARGE, "id": "loan-watch:l1:1:1"}, {**CHARGE, "id": "loan-watch:l1:2:0"}
pm.put(base(outbox=[CHARGE, x], failures=3, halted={**HALT, "command": {"id": CHARGE["id"], "type": "charge-fine"}, "event": None}))
pushed = []
def see(call):  # another writer between the read and the write of the command
    if not pushed and call.op == "update_one" and call.args[1].get("$set", {}).get("halted", 1) is None:
        pushed.append(1)
        pm.rows.update_one({"_id": "l1"}, {"$push": {"outbox": y}})
on_mongo(see)
code = app.ops_skip_instance("pm_loan_watch_1", "l1", CHARGE["id"])[0]
after = pm.doc()
return {"pushed": len(pushed), "code": code, "outbox": ids(after), "halted": after["halted"], "counts": counts(after)}
""")
    assert got == {"pushed": 1, "code": 0, "outbox": ["loan-watch:l1:1:1", "loan-watch:l1:2:0"], "halted": None, "counts": []}


# blueprint-test: P1002-13.skip-instance-refuses-another-id
@both
def test_skip_instance_with_another_id_is_refused_and_changes_nothing(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
seen = []
for halt in ({"command": {"id": CHARGE["id"], "type": "charge-fine"}, "event": None}, {"command": None, "event": {"id": "7", "type": "x"}}):
    pm.put(base(outbox=[CHARGE], failures=3, halted={**HALT, **halt}))
    before = pm.doc()
    told = ops("skip-instance", "pm_loan_watch_1", "l1", "wrong")
    seen.append([told.code, told.answer["error"], pm.doc() == before])
return seen
""")
    assert got == [[1, "WRONG_EVENT", True]] * 2


THROWN = """
class Odd(BaseException):
    pass
class Coded(Exception):
    code = 7
THROWN = [Odd("boom"), Coded("boom"), KeyError({"message": "boom"})]
"""


# blueprint-test: R6-6.step-throw-counts-on-instance
@both
def test_a_step_that_throws_anything_halts_its_instance_alone(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + THROWN + """
current, seen = [None], []
def step(real, *args):
    raise current[0]
pm.steps(on_event=step)
for current[0] in THROWN:
    pm.put(base())
    pm.inbox.delete_many({})
    ended = thrown(lambda: pm.handle(RENEWED(2))) is None
    doc = pm.doc()
    halted = doc["halted"]
    seen.append([ended, doc["stepFailures"], doc["failingStep"], halted["attempts"], "boom" in halted["error"], halted["event"]["id"],
                 doc["position"], pm.waiting()])
return seen
""")
    assert got == [[True, 3, "event:2", 3, True, "2", 1, ["l1:2"]]] * 3


# blueprint-test: R6-6.send-throw-counts-on-instance
@both
def test_a_send_that_throws_anything_halts_its_instance_after_three(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + THROWN + """
current, seen = [None], []
def send(entry):
    raise current[0]
for current[0] in THROWN:
    sent = pm.sends(send)
    pm.put(base(outbox=[CHARGE]))
    escaped = 0
    for _ in range(6):
        escaped += thrown(pm.dispatch) is not None
        advance(60_000)
    doc = pm.doc()
    halted = doc["halted"]
    seen.append([len(sent), doc["failures"], halted["attempts"], halted["command"]["id"], "boom" in halted["error"], ids(doc), escaped])
return seen
""")
    assert got == [[3, 3, 3, "loan-watch:l1:1:0", True, ["loan-watch:l1:1:0"], 0]] * 3


# blueprint-test: R6-6.refused-commit-counts-on-instance
@both
def test_a_commit_that_the_read_store_refuses_halts_its_instance_alone(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
sent = pm.sends()
only = lambda validator: get_db().command("collMod", "pm_loan_watch", validator=validator)
pm.put(base())
only({"position": {"$ne": 2}})
ended = thrown(lambda: pm.handle(RENEWED(2))) is None
doc = pm.doc()
step = [ended, doc["position"], doc["stepFailures"], doc["failingStep"], doc["halted"]["attempts"], doc["halted"]["event"]["id"], pm.waiting()]
only({})
for one in ("t1", "t2"):
    pm.put(base(_id=one, state={"id": one}, timers={"remind": DUE}, nextDue=DUE["due"]))
only({"$or": [{"_id": {"$ne": "t1"}}, {"timers.remind": {"$exists": True}}]})
pm.ticks(4)
until(lambda: sent)
t1 = pm.doc("t1")
return {"step": step, "timer": [t1["halted"]["attempts"], t1["halted"]["event"], "remind" in t1["timers"]], "sent": [c["data"]["id"] for c in sent]}
""")
    assert got == {"step": [True, 1, 3, "event:2", 3, "2", ["l1:2"]], "timer": [3, {"id": "a1", "type": "timer:remind"}, True], "sent": ["t2"]}


# blueprint-test: R6-6.refused-count-goes-to-the-subscription
@both
def test_a_failure_whose_count_the_read_store_refuses_too_goes_to_the_subscription(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
pm.put(base(_id="other"))
get_db().command("collMod", "pm_loan_watch", validator={"_id": {"$ne": "l1"}})
error = thrown(lambda: pm.handle(OPENED(2)))
return {"kind": error and rule.classify(error), "stored": pm.doc()}
""")
    assert got == {"kind": "fatal", "stored": None}


# blueprint-test: R6-6.unreadable-record-holds-up-nobody
@both
def test_a_record_no_step_can_read_halts_alone_and_the_others_are_served(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
sent = pm.sends()
bad = base(_id="bad", timers={"remind": None})
del bad["nextDue"]
pm.put(bad)
pm.put(base(_id="owes", outbox=[CHARGE]))
pm.put(base(timers={"remind": DUE}, nextDue=DUE["due"]))
pm.started()
until(lambda: len(sent) == 2 and pm.doc("bad")["halted"] is not None)
return {"sent": sorted(c["type"] for c in sent), "listed": [[one["instance"], one["attempts"]] for one in pm.halted()]}
""")
    assert got == {"sent": ["library.fine.charge-fine", REMIND], "listed": [["bad", 3]]}


# blueprint-test: R8-4.far-timer-does-not-spin
@both
def test_a_timer_due_in_thirty_days_does_not_keep_the_engine_busy(target):
    far = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    body = COUNTS + """
if input:
    pm.put(base(timers={"remind": {"armingId": "a", "due": input}}, nextDue=input))
reads = []
on_mongo(lambda call: reads.append(call.op) if call.op in READS else None)
pm.started()
wait(3000)
return len(reads)
"""
    with live_app(target) as app:
        without, with_timer = app.ask(body), app.ask(body, far)
    assert without > 10
    assert with_timer < 2 * without, (with_timer, without)


# blueprint-test: R8-5.failed-background-read-is-survived
@both
def test_a_failed_read_of_the_next_due_time_ends_nothing_and_is_made_up_for(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
import datetime as dt
sent = pm.sends()
pm.started()
wait(400)
failures = []
def see(call):
    of_tick = call.op == "find" and "nextDue" in call.args[0]
    if call.collection == "pm_loan_watch" and (of_tick or call.op == "find_one" and call.kwargs.get("sort")):
        failures.append(of_tick)
        raise lost_read_store() if len(failures) % 2 == 0 else RuntimeError("refused")
heal = on_mongo(see)
opened = OPENED(2)
opened["data"]["remindAt"] = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(milliseconds=1200)).isoformat()
pm.handle(opened)
until(lambda: failures.count(True) >= 2 and failures.count(False) >= 2)
heal()
until(lambda: sent, 8000)
return {"failures": len(failures) >= 2, "told": bool(logged("warning", "loan-watch") or logged("error", "loan-watch")), "sent": [c["type"] for c in sent]}
""")
    assert got == {"failures": True, "told": True, "sent": [REMIND]}


# blueprint-test: R6-6.stop-in-a-step-is-not-counted
@both
def test_an_interrupt_in_a_step_or_a_send_is_the_lanes_to_retry(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
pm.put(base())
pm.fails(99, KeyboardInterrupt("stopped"))
error = thrown(lambda: pm.handle(RENEWED(2)))
step = [counts(pm.doc()), pm.doc()["halted"]]
pm.put(base(outbox=[CHARGE]))
def stop(entry):
    raise asyncio.CancelledError("stopped")
sent = pm.sends(stop)
for _ in range(5):
    pm.dispatch()
    advance(60_000)
return {"kind": error and rule.classify(error), "step": step, "sends": len(sent), "send": [counts(pm.doc()), pm.doc()["halted"]]}
""")
    assert got == {"kind": "transient", "step": [[], None], "sends": 5, "send": [[], None]}


# blueprint-test: R6-6.unreadable-error-has-the-fixed-text
@both
def test_a_thrown_value_nobody_can_read_halts_with_the_fixed_text(target):
    with live_app(target, events=True) as app:
        got = app.ask("boot()\nfeed3()\n" + COUNTS + """
record_pauses()
def bad(*_):
    raise RuntimeError("no reading")
class NoText(Exception):
    __str__ = bad
class NoCause(Exception):
    __cause__ = property(bad)
class NoCode(Exception):
    def __getattribute__(self, name):
        bad()
class NoBase(BaseException):
    __str__ = __repr__ = bad
current, seen = [None], []
def step(real, *args):
    raise current[0]
def send(entry):
    raise current[0]
pm.steps(on_event=step)
for n, current[0] in enumerate([NoText(), NoCause("x"), NoCode("x"), NoBase()]):
    sid = f"rows_{n}"
    ensure(sid)
    def handle(event, value=current[0]):
        raise value
    subscribe(sid, key=lambda event: "one", handle=handle)
    until_state("halted", sid)
    told = [status(sid)]
    pm.put(base())
    pm.handle(RENEWED(2))
    told.append(pm.doc()["halted"])
    pm.put(base(outbox=[CHARGE]))
    pm.sends(send)
    for _ in range(4):
        pm.dispatch()
        advance(60_000)
    told.append(pm.doc()["halted"])
    seen.append([[h["attempts"], h["error"]] for h in told])
return [seen, CHARGE["id"]]
""")
    seen, sent = got
    assert seen == [[[3, "unreadable error"], [3, "unreadable error"], [3, f"charge-fine ({sent}) not sent: unreadable error"]]] * 4


# blueprint-test: R6-6.cause-chain-is-read-32-links-deep
@both
def test_a_cause_chain_is_read_32_links_deep(target):
    with live_app(target) as app:
        got = app.ask("""
def chain(at):
    error = None
    for link in range(40, 0, -1):
        inner, error = error, lost_event_store() if link == at else RuntimeError(f"link {link}")
        error.__cause__ = inner
    return error
return [rule.classify(chain(32)), rule.classify(chain(33))]
""")
    assert got == ["transient", "fatal"]


# blueprint-test: R6-1.step-keeps-the-send-count
@both
def test_a_step_in_between_keeps_the_count_of_the_command_in_the_outbox(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
sent = pm.sends(broken)
pm.put(base(outbox=[CHARGE]))
pm.dispatch()
pm.handle(RENEWED(2))
for _ in range(6):
    pm.quiet()
    advance(60_000)
    pm.ticks()
doc = pm.doc()
return {"sent": len(sent), "failures": doc["failures"], "command": doc["halted"]["command"], "position": doc["position"]}
""")
    assert got == {"sent": 3, "failures": 3, "command": {"id": "loan-watch:l1:1:0", "type": "charge-fine"}, "position": 2}


# blueprint-test: R6-1.steps-are-guarded-on-the-real-store
@both
def test_a_commit_is_guarded_by_position_halt_and_arming(target):
    with live_app(target) as app:
        got = app.ask(STEP + """
seen = []
def run(stored, commit, push=False):
    pm.put(stored)
    if push:
        pm.rows.update_one({"_id": "l1"}, {"$push": {"outbox": CHARGE}})
    before = pm.doc()
    applied = commit()
    seen.append([applied, pm.doc() == before, ids(pm.doc())])
event = lambda: commit_event(step_of(base(), RENEWED(2)), 2)
armed = lambda one: base(timers={"remind": {**DUE, "armingId": one}})
run(base(), event, push=True)
run(base(position=5), event)
run(base(halted=HALT), event)
run(armed("a9"), lambda: commit_timer(firing(armed("a1")), armed("a1")))
return seen
""")
    missed = [False, True, []]
    assert got == [[True, False, ["loan-watch:l1:1:0"]], missed, missed, missed]


# blueprint-test: R6-1.rival-first-step-is-kept
@both
def test_of_two_first_steps_of_one_event_the_first_is_kept(target):
    with live_app(target) as app:
        got = app.ask(STEP + """
a, b = step_of(None, OPENED(1)), step_of(None, OPENED(1))
applied = [commit_event(a, 1), commit_event(b, 1)]
every = list(pm.rows.find())
return {"applied": applied, "count": len(every), "position": every[0]["position"], "arming": every[0]["timers"] == a.record["timers"]}
""")
    assert got == {"applied": [True, False], "count": 1, "position": 1, "arming": True}


# blueprint-test: S7.tick-loads-only-due-instances
@both
def test_a_tick_loads_the_one_instance_that_is_due(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
sent = pm.sends()
late = "2099-01-01T00:00:00.000Z"
pm.rows.insert_many([base(_id=f"w{i}", timers={"remind": {"armingId": "w", "due": late}}, nextDue=late) for i in range(500)])
pm.put(base(timers={"remind": DUE}, nextDue=DUE["due"]))
loaded = []
find, find_one = Collection.find, Collection.find_one
def seen_find(self, *args, **kwargs):
    rows = list(find(self, *args, **kwargs)) if self.name == "pm_loan_watch" else None
    if rows is None:
        return find(self, *args, **kwargs)
    loaded.append([row["_id"] for row in rows])
    return iter(rows)
def seen_one(self, *args, **kwargs):
    Collection.find = find  # the driver reads one row as a find of its own
    row = find_one(self, *args, **kwargs)
    Collection.find = seen_find
    if self.name == "pm_loan_watch":
        loaded.append([] if row is None else [row["_id"]])
    return row
Collection.find, Collection.find_one = seen_find, seen_one
pm.started()
until(lambda: sent)
wait(1000)
flat = [one for ids_ in loaded for one in ids_]
return {"due": "l1" in flat, "others": len({one for one in flat if one != "l1"}), "most": max(map(len, loaded)), "ticks": len(loaded) > 6,
        "sent": [c["type"] for c in sent]}
""")
    # the wake reads the next due time, and that of one waiting instance is it
    assert got.pop("others") <= 1
    assert got == {"due": True, "most": 1, "ticks": True, "sent": [REMIND]}


# blueprint-test: P0006-6.sent-command-is-not-repeated-after-a-crash
@both
def test_a_command_whose_event_is_stored_already_is_not_run_again(target):
    with live_app(target, events=True) as app:
        got = app.ask("boot()\nstarted()\n" + COUNTS + """
from shared.reaction import minted_from
pm.put(base(outbox=[CHARGE]))
one = minted_from(CHARGE["id"])
append("library.fine.fine-charged", f"/fine/{one}", {**CHARGE["data"], "id": one}, causation=CHARGE["id"], correlation=CHARGE["id"])
before = [e["causation"] for e in events("library.fine.fine-charged")]
pm.dispatch()
after = pm.doc()
return {"before": before, "outbox": after["outbox"], "fines": len(events("library.fine.fine-charged")), "counts": counts(after)}
""")
    assert got == {"before": ["loan-watch:l1:1:0"], "outbox": [], "fines": 1, "counts": []}


# blueprint-test: P0006-4.replayed-feed-changes-nothing
@both
def test_the_feed_replayed_over_a_retired_instance_changes_nothing(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
sent = pm.sends()
returned = {**HELD(3), "type": "library.loan.loan-returned", "data": {"id": "l1"}}
feed_ = [OPENED(1), OVERDUE(2), returned]
for event in feed_:
    pm.handle(event)
pm.quiet()
before, commands = pm.doc(), len(sent)
for event in feed_:
    pm.handle(event)
pm.ticks()
return {"retired": before["retired"], "commands": commands, "same": pm.doc() == before, "more": len(sent) - commands}
""")
    assert got == {"retired": True, "commands": 2, "same": True, "more": 0}


# blueprint-test: S3-process.ticks-do-not-overlap
@both
def test_a_tick_that_takes_three_intervals_never_runs_beside_another(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
sent = pm.sends()
for one in ("l1", "l2", "l3"):
    pm.put(base(_id=one, state={"id": one}, timers={"remind": DUE}, nextDue=DUE["due"]))
open_, most, ticks = [], [0], []
def see(call):
    if call.op == "find" and "outbox.0" in call.args[0]:
        ticks.append(1)
        open_.append(1)
        most[0] = max(most[0], len(open_))
        wait(750)
        open_.pop()
on_mongo(see)
pm.started()
begun = until(lambda: len(ticks) >= 4 and len(sent) >= 3)
wait(500)
return {"most": most[0], "ticks": begun, "sent": sorted(c["data"]["id"] for c in sent)}
""")
    assert got == {"most": 1, "ticks": True, "sent": ["l1", "l2", "l3"]}


# blueprint-test: S3-process.instances-step-side-by-side
@both
def test_an_instance_whose_send_hangs_holds_back_no_other(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
go, done = threading.Event(), []
def send(entry):
    if entry["id"] == CHARGE["id"]:
        go.wait()
    done.append(entry["data"]["id"])
pm.sends(send)
pm.put(base(outbox=[CHARGE]))
pm.put(base(_id="l2", state={"id": "l2"}, timers={"remind": DUE}, nextDue=DUE["due"]))
pm.tick()
until(lambda: done)
pm.handle({**HELD(5), "data": {"id": "l2", "heldFor": "r9"}})
before = {"done": list(done), "position": pm.doc("l2")["position"], "first": len(pm.doc()["outbox"])}
go.set()
until(lambda: len(done) == 2)
return {"before": before, "done": done}
""")
    assert got == {"before": {"done": ["l2"], "position": 5, "first": 1}, "done": ["l2", "f1"]}


# blueprint-test: S3-process.resend-waits-its-delay
@both
def test_a_command_that_loses_its_race_waits_longer_each_time(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
times = []
def send(entry):
    times.append(time.monotonic())
    raise Later("race")
pm.sends(send)
pm.put(base(outbox=[CHARGE]))
pm.started()
until(lambda: len(times) == 5, 20_000)
return {"pauses": [(b - a) * 1000 for a, b in zip(times, times[1:])], "counts": counts(pm.doc())}
""")
    assert got["counts"] == [] and len(got["pauses"]) == 4, got
    assert all(pause >= least for pause, least in zip(got["pauses"], (500, 1000, 2000, 4000), strict=True)), got


# blueprint-test: S3-process.send-and-step-counts-are-apart
@both
def test_a_failing_step_does_not_use_up_the_attempts_of_a_command(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
go = threading.Event()
def send(entry):
    go.wait()
    raise RuntimeError("broken")
pm.sends(send)
pm.fails(2)
pm.put(base(outbox=[CHARGE], failures=2))
pm.handle(RENEWED(2))
between = pm.doc()
go.set()
until(lambda: pm.doc()["halted"])
halted = pm.doc()["halted"]
return {"halted": between["halted"], "failures": between["failures"], "position": between["position"], "command": halted["command"]["id"],
        "attempts": halted["attempts"]}
""")
    assert got == {"halted": None, "failures": 2, "position": 2, "command": "loan-watch:l1:1:0", "attempts": 3}


# blueprint-test: R7-9.waiting-instances-starve-nobody
@both
def test_a_page_of_instances_that_wait_for_their_resend_starves_nobody(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
answer = [later]
sent = pm.sends(lambda entry: answer[0](entry))
pm.rows.insert_many([base(_id=f"a{i}", outbox=[{**CHARGE, "id": f"loan-watch:a{i}:1:0"}]) for i in range(300)])
advance(60_000)
pm.ticks()
until(lambda: len(sent) == 300)
pm.quiet()
sent.clear()
answer[0] = lambda entry: None
advance(-60_000)
pm.put(base(_id="z1", outbox=[{**CHARGE, "id": "loan-watch:z1:1:0"}]))
pm.put(base(_id="z2", state={"id": "z2"}, timers={"remind": DUE}, nextDue=DUE["due"]))
pm.tick()
until(lambda: len(sent) >= 2)
wait(200)
return sorted(c["id"] for c in sent)
""")
    assert got == ["loan-watch:z1:1:0", "loan-watch:z2:a1:0"]


# blueprint-test: R7-16.null-date-cancels-the-arming
@both
def test_a_timer_whose_date_became_null_is_no_longer_armed(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + """
pm.put(base(timers={"remind": DUE}, nextDue=DUE["due"]))
pm.handle(RENEWED(2, remindAt=None))
warned = len(logged("warning", "remind"))
pm.ticks()
return {"warned": warned, **{k: pm.doc()[k] for k in ("position", "timers", "nextDue", "outbox")}}
""")
    assert got == {"position": 2, "timers": {}, "nextDue": None, "outbox": [], "warned": 1}


EVENT_HALT = """
halt_on = lambda kind: base(halted={**HALT, "event": {"id": "2", "type": f"library.loan.{kind}"}}, stepFailures=3, failingStep="event:2", parked=True)
def in_inbox(event):
    pm.inbox.insert_one({"_id": "l1:" + event["id"], "instance": "l1", "position": event["position"], "event": event})
"""


# blueprint-test: R6-3.skip-keeps-a-late-park
@both
def test_an_event_parked_while_skip_instance_runs_is_still_drained(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + EVENT_HALT + """
pm.put(halt_on("loan-renewed"))
in_inbox(RENEWED(2))
late = []
def see(call):  # the worker parks an event after the delete and before the halt is lifted
    if not late and call.op == "update_one" and call.args[1].get("$set", {}).get("halted", 1) is None:
        late.append(1)
        pm.engine.park("l1", HELD(3))
on_mongo(see)
code = app.ops_skip_instance("pm_loan_watch_1", "l1", "2")[0]
doc = pm.doc()
before = {"late": len(late), "code": code, "halted": doc["halted"], "parked": doc["parked"], "inbox": pm.waiting()}
pm.ticks(4)
after = pm.doc()
return {"before": before, "position": after["position"], "inbox": pm.waiting(), "parked": "parked" in after, "timers": after["timers"]}
""")
    assert got == {"before": {"late": 1, "code": 0, "halted": None, "parked": True, "inbox": ["l1:3"]}, "position": 3, "inbox": [],
                   "parked": False, "timers": {}}


# blueprint-test: R3-11.skip-of-an-event-halt-drops-the-parked-event
@both
def test_skip_instance_on_a_halted_event_drops_it_and_applies_the_next(target):
    with live_app(target) as app:
        got = app.ask(COUNTS + EVENT_HALT + """
sent = pm.sends()
pm.put(halt_on("loan-overdue"))
in_inbox(OVERDUE(2))
in_inbox(HELD(3))
code = ops("skip-instance", "pm_loan_watch_1", "l1", "2").code
doc = pm.doc()
before = {"code": code, "halted": doc["halted"], "counts": counts(doc), "parked": doc["parked"], "inbox": pm.waiting()}
pm.ticks(4)
after = pm.doc()
return {"before": before, "position": after["position"], "inbox": pm.waiting(), "parked": "parked" in after, "outbox": after["outbox"],
        "sent": len(sent)}
""")
    assert got == {"before": {"code": 0, "halted": None, "counts": [], "parked": True, "inbox": ["l1:3"]}, "position": 3, "inbox": [],
                   "parked": False, "outbox": [], "sent": 0}
