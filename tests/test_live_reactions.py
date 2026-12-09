"""Policies, process manager commands and outbound handlers of a generated app under the failure rule, on real stores."""

from __future__ import annotations

import json

from family_app import VECTORS
from live import both, live_app

FINE = """
import dataclasses
import policies
BLOCK, STOCK = "policy_block_on_fee_1", "policy_stock_first_copy_1"
def fine_charged(one, reader):
    append("library.fine.fine-charged", f"/fine/{one}", {"id": one, "readerId": reader, "loanId": "l1", "amount": 200})
def cataloged(one):
    append("library.title.title-cataloged", f"/title/{one}", {"id": one, "title": "T", "authors": "A", "isbn": "i", "year": 2020, "subjects": ["S"],
           "genre": "g", "branch": "b", "lat": 1, "lng": 2, "inventoryNumber": f"n-{one}", "shelfMark": "s"})
def stored(subject):
    return next(e for e in store.recent(100) if e.subject == subject)
def numbered(event, one):
    return dataclasses.replace(event, id=one)
"""
PM = """
pm = LoanWatch()
class Later(Exception):
    transient = True
"""


# blueprint-test: R3-1.reaction-to-a-malformed-id-is-final
@both
def test_a_policy_whose_target_id_no_store_takes_passes_its_event(target):
    with live_app(target) as app:
        got = app.ask(FINE + """
boot()
started()
sent = on_command(lambda name, data: None)
fine_charged("e1", "a.1")
follow(BLOCK)
last = store.head()
until_cursor(last, BLOCK)
return {"sent": len(sent), "state": status(BLOCK)["state"], "attempts": status(BLOCK)["attempts"], "passed": position(BLOCK) == last,
        "stored": len(events())}
""")
    assert got == {"sent": 1, "state": "running", "attempts": 0, "passed": True, "stored": 1}


COPIES = "model/circulation.esdm.yaml"
OMITTED = [
    {"file": COPIES, "from": "    shelfMark: { type: string }\n  required: [titleId,",
     "to": "    shelfMark: { type: string }\n    id: { type: string }\n    isbn: { type: string }\n  required: [titleId,"},
    {"file": COPIES, "from": "    status: { type: string, default: available }\n  required: [id, titleId,",
     "to": "    status: { type: string, default: available }\n    isbn: { type: string }\n  required: [id, titleId,"},
]


# blueprint-test: P0005.omitted-field-is-not-filled-by-name
@both
def test_a_field_that_the_mapping_omits_is_not_filled_by_its_name(target):
    with live_app(target, edits=OMITTED) as app:
        got = app.ask(FINE + """
boot()
started()
cataloged("t1")
policies.on_stock_first_copy(stored("/title/t1"))
return [[e["subject"] == f"/copy/{e['data']['id']}", e["data"]["id"] != "t1", e["data"]["titleId"], "isbn" in e["data"]]
        for e in events("library.copy.copy-added")]
""")
    assert got == [[True, True, "t1", False]]


# blueprint-test: R4-6.reaction-command-carries-its-own-id
@both
def test_the_command_of_a_reaction_carries_the_id_of_the_reaction(target):
    with live_app(target) as app:
        got = app.ask(FINE + PM + """
boot()
started()
cataloged("t1")
policies.on_stock_first_copy(numbered(stored("/title/t1"), "41"))
pm.put(base(outbox=[CHARGE]))
pm.dispatch()
return [[e["correlation"], e["causation"]] for kind in ("library.copy.copy-added", "library.fine.fine-charged") for e in events(kind)]
""")
    assert got == [["policy_stock_first_copy_1:41:0"] * 2, ["loan-watch:l1:1:0"] * 2]


# blueprint-test: R3-8.reaction-create-keeps-uuidv5
@both
def test_a_create_of_a_reaction_handled_twice_mints_one_id(target):
    with live_app(target) as app:
        got = app.ask(FINE + """
boot()
started()
cataloged("t1")
event = numbered(stored("/title/t1"), "41")
policies.on_stock_first_copy(event)
policies.on_stock_first_copy(event)
return [[e["subject"], e["causation"]] for e in events("library.copy.copy-added")]
""")
    wanted = next(case for case in json.loads((VECTORS / "minted-id-v5.json").read_text())["cases"] if case["id"] == "policy")["expect"]["value"]
    assert got == [[f"/copy/{wanted}", "policy_stock_first_copy_1:41:0"]]


# blueprint-test: R5-1.sent-command-is-pulled-alone
@both
def test_a_sent_command_leaves_the_outbox_alone_while_another_writer_works_on_the_record(target):
    with live_app(target, events=False) as app:
        got = app.ask(PM + """
following = {**CHARGE, "id": "loan-watch:l1:25:0"}
def send(entry):
    if len(sent) == 1:
        pm.rows.update_one({"_id": "l1"}, {"$set": {"position": 25, "timers.overdue": {"armingId": "a9", "due": LATER["dueAt"]}},
                                           "$push": {"outbox": following}})
sent = pm.sends(send)
pm.put(base(position=10, outbox=[CHARGE]))
pm.dispatch()
after = pm.doc()
left, went = [o["id"] for o in after["outbox"]], [c["id"] for c in sent]
return {"gone": CHARGE["id"] not in left, "once": went.count(CHARGE["id"]), "next": (left + went).count(following["id"]),
        "position": after["position"], "arming": after["timers"]["overdue"]["armingId"]}
""")
    assert got == {"gone": True, "once": 1, "next": 1, "position": 25, "arming": "a9"}


# blueprint-test: R5-1.sent-command-clears-only-its-count
@both
def test_one_update_removes_a_sent_command_and_its_count(target):
    with live_app(target, events=False) as app:
        got = app.ask(PM + """
def send(entry):
    if len(sent) > 1:
        raise Later("later")
sent = pm.sends(send)
pm.put(base(outbox=[CHARGE, {**CHARGE, "id": "loan-watch:l1:1:1"}], failures=2))
writes = []
on_mongo(lambda call: writes.append(call.args[1]) if call.op in WRITES and call.collection == "pm_loan_watch" else None)
pm.dispatch()
after = pm.doc()
return {"writes": writes, "outbox": [o["id"] for o in after["outbox"]], "failures": "failures" in after}
""")
    assert got == {"writes": [{"$pull": {"outbox": {"id": "loan-watch:l1:1:0"}}, "$unset": {"failures": ""}}],
                   "outbox": ["loan-watch:l1:1:1"], "failures": False}


LOSE = """
lost = []
def lose(field):
    def see(call):
        if call.op == "update_one" and field in call.args[1].get("$set", {}):
            lost.append(1)
            if len(lost) == 1:
                raise lost_read_store()
    on_mongo(see)
"""


# blueprint-test: R5-3.step-count-survives-a-store-outage
@both
def test_a_step_count_the_read_store_loses_once_is_written_again(target):
    with live_app(target, events=False) as app:
        got = app.ask(PM + LOSE + """
runs = pm.fails(99)
lose("stepFailures")
pm.put(base())
pm.handle(RENEWED(2))
after = pm.doc()
return {"lost": len(lost) > 1, "runs": len(runs), "stepFailures": after["stepFailures"], "attempts": after["halted"]["attempts"]}
""")
    assert got == {"lost": True, "runs": 3, "stepFailures": 3, "attempts": 3}


# blueprint-test: R5-3.send-count-survives-a-store-outage
@both
def test_a_send_count_the_read_store_loses_once_is_written_again(target):
    with live_app(target, events=False) as app:
        got = app.ask(PM + LOSE + """
def send(entry):
    raise RuntimeError("broken")
sent = pm.sends(send)
lose("failures")
pm.put(base(outbox=[CHARGE]))
for _ in range(6):
    thrown(pm.dispatch)
    advance(60_000)
after = pm.doc()
return {"lost": len(lost) > 1, "sent": len(sent), "failures": after["failures"], "attempts": after["halted"]["attempts"]}
""")
    assert got == {"lost": True, "sent": 3, "failures": 3, "attempts": 3}


# blueprint-test: P1002-2.third-failed-send-halts-the-instance
@both
def test_the_third_counted_send_halts_its_instance_and_no_other(target):
    with live_app(target, events=False) as app:
        got = app.ask(PM + """
x, other = {**CHARGE, "id": "loan-watch:l1:1:1"}, {**CHARGE, "id": "loan-watch:l2:1:0"}
plan = ["real", "outage", "real", "real"]
def send(entry):
    if entry["id"] == CHARGE["id"]:
        raise lost_event_store() if plan.pop(0) == "outage" else RuntimeError("broken")
sent = pm.sends(send)
pm.put(base(outbox=[CHARGE, x]))
pm.put(base(_id="l2", state={"id": "l2"}, outbox=[other]))
for _ in range(8):
    pm.ticks()
    advance(60_000)
after = pm.doc()
went = [c["id"] for c in sent]
return {"charge": went.count(CHARGE["id"]), "x": went.count(x["id"]), "other": went.count(other["id"]), "failures": after["failures"],
        "command": after["halted"]["command"]["id"], "attempts": after["halted"]["attempts"], "outbox": [o["id"] for o in after["outbox"]],
        "critical": len(logged("critical"))}
""")
    assert got == {"charge": 4, "x": 0, "other": 1, "failures": 3, "command": "loan-watch:l1:1:0", "attempts": 3,
                   "outbox": ["loan-watch:l1:1:0", "loan-watch:l1:1:1"], "critical": 1}


# blueprint-test: P1002-6.wrong-command-counts
@both
def test_a_refusal_of_the_command_itself_counts_and_halts(target):
    with live_app(target, events=False) as app:
        got = app.ask(PM + """
from shared.errors import BadInput, InvalidId
current, seen = [None], []
def send(entry):
    raise current[0]
for current[0] in (InvalidId("no id"), BadInput("bad", [])):
    sent = pm.sends(send)
    pm.put(base(outbox=[CHARGE]))
    for _ in range(6):
        pm.dispatch()
        advance(60_000)
    halted = pm.doc()["halted"]
    seen.append([rule.error_code(current[0]), len(sent), halted["command"]["id"], halted["attempts"]])
return seen
""")
    assert got == [[code, 3, "loan-watch:l1:1:0", 3] for code in ("INVALID_ID", "INVALID_INPUT")]


# blueprint-test: R10-4.taken-subject-is-final-for-a-process-manager
@both
def test_a_taken_subject_is_final_for_a_process_manager(target):
    with live_app(target, events=False) as app:
        got = app.ask(PM + """
from shared.errors import SubjectNotPristine
def send(entry):
    raise SubjectNotPristine("/fine/f1")
sent = pm.sends(send)
pm.put(base(outbox=[CHARGE]))
for _ in range(3):
    pm.dispatch()
    advance(60_000)
doc = pm.doc()
return {"sent": len(sent), "warned": len(logged("warning", CHARGE["id"])), "outbox": doc["outbox"], "halted": doc["halted"],
        "failures": "failures" in doc}
""")
    assert got == {"sent": 1, "warned": 1, "outbox": [], "halted": None, "failures": False}


# blueprint-test: P1002-6.lost-race-of-a-reaction-is-retried
@both
def test_a_reaction_that_loses_its_race_is_sent_until_it_goes_through(target):
    with live_app(target) as app:
        got = app.ask(FINE + PM + """
from shared.errors import ConcurrencyConflict, ConcurrentWrite
boot()
started()
record_pauses()
sends, effects = {}, {}
def race(name, data):
    cause = reaction.cause()
    sends[cause] = sends.get(cause, 0) + 1
    if sends[cause] <= 5:
        raise ConcurrencyConflict("c", 3)
    if sends[cause] == 6:
        raise ConcurrentWrite("c", "b", 3)
    effects[cause] = effects.get(cause, 0) + 1
    return {}
record_commands(race)
pm.put(base(outbox=[CHARGE]))
for _ in range(9):
    pm.dispatch()
    advance(60_000)
fine_charged("e1", "r1")
follow(BLOCK)
settled(BLOCK)
doc, record = pm.doc(), subscription_record(BLOCK)
return {"sends": list(sends.values()), "effects": list(effects.values()), "failures": "failures" in doc, "halted": doc["halted"],
        "counts": record.get("failures", {}), "attempts": record["attempts"]}
""")
    assert got == {"sends": [7, 7], "effects": [1, 1], "failures": False, "halted": None, "counts": {}, "attempts": 0}


# blueprint-test: P1002-6.infrastructure-failure-reaches-the-rule
@both
def test_a_policy_whose_command_finds_no_store_retries_and_is_sent_once_more(target):
    with live_app(target) as app:
        got = app.ask(FINE + """
boot()
started()
shown = []
def take(name, data):
    if len(sent) == 1:
        raise lost_event_store()
    shown.append([status(BLOCK)["state"], status(BLOCK)["attempts"]])
    return {}
sent = record_commands(take)
fine_charged("e1", "r1")
follow(BLOCK)
settled(BLOCK)
until_state("running", BLOCK)
return {"shown": shown, "sent": len(sent), "state": status(BLOCK)["state"]}
""")
    assert got == {"shown": [["retrying", 0]], "sent": 2, "state": "running"}


# blueprint-test: P1002-6.waiting-command-holds-back-the-next
@both
def test_a_command_that_waits_holds_back_the_next_one_of_its_instance(target):
    with live_app(target, events=False) as app:
        got = app.ask(PM + """
def send(entry):
    if len(sent) <= 2:
        raise lost_event_store()
sent = pm.sends(send)
pm.put(base(outbox=[CHARGE, {**CHARGE, "id": "loan-watch:l1:1:1"}]))
for _ in range(6):
    pm.dispatch()
    advance(60_000)
return {"sent": [c["id"][-1] for c in sent], "left": len(pm.doc()["outbox"])}
""")
    assert got == {"sent": ["0", "0", "0", "1"], "left": 0}


HELD = """
boot()
started()
go, begun, done = threading.Event(), [], []
def take(name, data):
    one = data.get("titleId") or data["id"]
    begun.append(one)
    if one == input[0]:
        go.wait()
    done.append(one)
    return {}
record_commands(take)
"""
RELEASED = """
until(lambda: input[1] in done)
wait(200)
before = {"begun": sorted(begun), "done": list(done)}
go.set()
until(lambda: len(done) == 3)
return {"before": before, "done": done}
"""


# blueprint-test: P1002-9.policy-lane-is-the-target
@both
def test_the_commands_of_a_policy_for_one_target_go_out_in_order(target):
    with live_app(target) as app:
        got = app.ask(FINE + HELD + """
for fine, reader in (("f1", "r1"), ("f2", "r1"), ("f3", "r2")):
    fine_charged(fine, reader)
follow(BLOCK)
""" + RELEASED, ["r1", "r2"])
    assert got == {"before": {"begun": ["r1", "r2"], "done": ["r2"]}, "done": ["r2", "r1", "r1"]}


# blueprint-test: P1002-9.minting-policy-lane-is-the-source
@both
def test_a_policy_whose_command_creates_keeps_the_order_of_its_source(target):
    with live_app(target) as app:
        got = app.ask(FINE + HELD + """
for title in ("t1", "t1", "t2"):
    cataloged(title)
follow(STOCK)
""" + RELEASED, ["t1", "t2"])
    assert got == {"before": {"begun": ["t1", "t2"], "done": ["t2"]}, "done": ["t2", "t1", "t1"]}


# blueprint-test: P1002-12.send-count-survives-a-restart
@both
def test_a_command_with_two_stored_failures_gets_one_send_also_after_a_restart(target):
    body = PM + """
if input:
    pm.put(base(outbox=[CHARGE], failures=2))
def send(entry):
    raise RuntimeError("broken")
sent = pm.sends(send)
pm.started()
wait(1500)
halted = pm.doc()["halted"]
return {"sent": len(sent), "command": halted["command"]["id"], "attempts": halted["attempts"]}
"""
    halted = {"command": "loan-watch:l1:1:0", "attempts": 3}
    with live_app(target, events=False) as app:
        assert app.ask(body, True) == {"sent": 1, **halted}
        assert app.ask(body, False) == {"sent": 0, **halted}


# blueprint-test: S3-reaction.events-store-their-causation
@both
def test_the_events_of_a_policy_and_a_process_manager_store_their_causation(target):
    with live_app(target) as app:
        got = app.ask(FINE + PM + """
boot()
started()
cataloged("t1")
source = stored("/title/t1").id
follow(STOCK)
until(lambda: events("library.copy.copy-added"))
pm.put(base(outbox=[CHARGE]))
pm.dispatch()
of = lambda kind: [e["causation"] for e in events(kind)]
return {"source": source, "copy": of("library.copy.copy-added"), "fine": of("library.fine.fine-charged")}
""")
    assert (got["copy"], got["fine"]) == ([f"policy_stock_first_copy_1:{got['source']}:0"], ["loan-watch:l1:1:0"])


# blueprint-test: S3-reaction.repeated-reaction-has-one-effect
@both
def test_a_reaction_handled_again_has_one_effect(target):
    with live_app(target) as app:
        got = app.ask(FINE + """
boot()
started()
cataloged("t1")
title = stored("/title/t1")
failed = [repr(e) for e in together(*[lambda: policies.on_stock_first_copy(title)] * 2) if e is not None]
policies.on_stock_first_copy(title)
copies = [e["subject"] for e in events("library.copy.copy-added")]
append("library.reader.reader-registered", "/reader/r1", {"id": "r1", "name": "R", "email": "r1@example.org"})
append("library.reader.card-issued", "/reader/r1", {"id": "r1"})
fine_charged("f1", "r1")
fine = stored("/fine/f1")
policies.on_block_on_fee(fine)
unblocked = post("/members/unblock-reader", {"id": "r1"}).status
policies.on_block_on_fee(fine)
return {"failed": failed, "copies": copies == ["/copy/" + reaction.minted_from(f"{STOCK}:{title.id}:0")], "unblocked": unblocked,
        "blocked": [e["causation"] == f"{BLOCK}:{fine.id}:0" for e in events("library.reader.reader-blocked")],
        "last": [e["type"] for e in events() if e["subject"] == "/reader/r1"][-1]}
""")
    assert got == {"failed": [], "copies": True, "unblocked": 200, "blocked": [True], "last": "library.reader.reader-unblocked"}
