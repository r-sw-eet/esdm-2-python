"""What a generated app refuses, lets through and stores, on real stores."""

from __future__ import annotations

import functools

from live import both, live_app, on_postgres
from test_live_proposals import CORE, DESK, READY, edited

courses = functools.partial(live_app, example="courses")
RULES = READY + """
OPENED, BOOKED = "courses.course.course-opened", "courses.enrolment.seat-booked"
def code(answer):
    if answer.status == 200:
        return 200
    details = answer.body["details"]
    return " ".join(str(part) for part in (answer.status, details["errorCode"], details.get("invariant")) if part is not None)
send = lambda path, **data: code(post("/enrolment/" + path, data))
old = lambda **data: append(OPENED, "/course/old", {"id": "old", "title": "Old", "seats": 5, "minimum": 1, "status": "open", **data})
"""
DETAILS = "    details: { type: object, description: 'Open: whatever the school writes down, kept as it is.' }\n  required: [id, title, seats, minimum]\n"
MINIMUM = "    id: { type: string }\n    minimum: { type: integer }\n"
NOTED = MINIMUM + "    note: { type: string }\n"
DELETE = ("esdm-extensions.io/lifecycle: mutate", "esdm-extensions.io/lifecycle: delete")


# blueprint-test: R10-1.unset-state-field-is-null
@both
def test_a_state_field_no_event_has_set_is_null_or_its_default(target):
    edits = edited(
        (DETAILS + "invariants:\n", DETAILS.replace("  required", "    note: { type: string }\n    rooms: { type: integer, default: 3 }\n  required")
         + "invariants:\n  - { name: no-empty-note, rule: 'note = null or note != \"\"' }\n  - { name: rooms-by-default, rule: rooms = 3 }\n"),
        (MINIMUM + "  required: [id, minimum]\n---", NOTED + "  required: [id, minimum]\n---"),
        (MINIMUM + "  required: [id, minimum]\npublishes: [minimum-changed]\n", NOTED + "  required: [id, minimum]\npublishes: [minimum-changed]\n"))
    edits.append({"file": "model/course.statemachine.yaml", "from": "{ command: change-minimum, from: [open] }",
                  "to": '{ command: change-minimum, from: [open], when: "note = null" }'})
    with courses(target, edits=edits) as app:
        got = app.ask(RULES + """
answer = opened()
one = answer.body.get("id")
return [code(answer), send("change-minimum", id=one, minimum=2), send("change-minimum", id=one, minimum=3, note="x"), send("change-minimum", id=one, minimum=4)]
""")
    assert got == [200, 200, 200, "409 GUARD_VIOLATION"]


# blueprint-test: R10-2.delete-is-not-judged-by-its-aggregate
@both
def test_a_command_that_ends_an_aggregate_is_not_judged_by_its_invariants(target):
    with courses(target, edits=edited(DELETE)) as app:
        got = app.ask(RULES + """
old(seats=0, minimum=5)
return [send("change-minimum", id="old", minimum=0), send("close-course", id="old", minimum=7), len(events())]
""")
    assert got == ["409 INVARIANT_VIOLATION a-course-has-seats", 200, 3]


# blueprint-test: R10-2.boundary-judges-a-delete
@both
def test_a_command_that_ends_an_aggregate_is_judged_by_every_boundary(target):
    opened = "  - boundedContext: enrolment\n    aggregate: course\n    event: course-opened\n    criteria: event.id = course\n"
    booked = "  - boundedContext: enrolment\n    event: seat-booked\n"
    with courses(target, edits=edited(
        DELETE,
        ("  - name: no-more-students-than-seats\n",
         '  - name: nobody-is-left-behind\n    rule: >-\n      count(events[type = "course-closed"]) = 0 or\n'
         '      count(events[type in ["seat-booked", "guest-booked"]]) = count(events[type = "seat-released"])\n  - name: no-more-students-than-seats\n'),
        ("consults:\n" + opened + booked, "consults:\n" + opened.replace("opened", "closed") + opened + booked))) as app:
        got = app.ask(RULES + """
one = opened().body["id"]
book(one, "s1")
before = send("close-course", id=one, minimum=1)
send("release-seat", course=one, student="s1")
return [before, send("close-course", id=one, minimum=1)]
""")
    assert got == ["409 INVARIANT_VIOLATION nobody-is-left-behind", 200]


# blueprint-test: R10-2.allowed-command-repairs-a-boundary
@both
def test_a_command_passes_a_broken_rule_of_a_boundary_when_the_model_allows_it(target):
    with courses(target) as app:
        got = app.ask(RULES + """
course = opened(seats=1).body["id"]
for student in ("s1", "s2", "s3"):
    append(BOOKED, f"/enrolment/b-{student}", {"booking": f"b-{student}", "course": course, "student": student, "price": 1, "channel": "web"})
release = lambda student: send("release-seat", course=course, student=student)
return [release("s1"), code(book(course, "s4")), release("s9"), release("s2"), release("s3")]
""")
    assert got == [200, "409 INVARIANT_VIOLATION no-more-students-than-seats", "409 INVARIANT_VIOLATION only-a-booked-seat-is-released", 200, 200]


# blueprint-test: R10-2.allowed-command-repairs-an-aggregate
@both
def test_a_command_passes_a_broken_rule_of_its_aggregate_when_the_model_allows_it(target):
    named = "kind: command\nname: change-minimum\n"
    allowed = named + "metadata: { annotations: { esdm-extensions.io/allowed-while-broken: the-minimum-fits-the-seats } }\n"
    with courses(target, edits=edited((named, allowed))) as app:
        got = app.ask(RULES + """
old(minimum=9)
return [send("change-minimum", id="old", minimum=n) for n in (8, 3, 6, 5)]
""")
    assert got == [200, 200, "409 INVARIANT_VIOLATION the-minimum-fits-the-seats", 200]


RAISE = ("name: raise-invoice\nscope: { domain: courses, boundedContext: office, aggregate: invoice }\ndata:\n  type: object\n  properties:\n"
         "    course: { type: string }\n")


# blueprint-test: R10-3.values-are-checked-at-the-door
@both
def test_the_value_words_of_a_command_are_checked_for_a_caller_and_not_for_a_policy(target):
    with courses(target, edits=edited((
        RAISE + "    student: { type: string }\n    price: { type: number }\n",
        RAISE + "    student: { type: string, maxLength: 3 }\n    price: { type: number, maximum: 5 }\n"
        "    lines: { type: array, items: { type: object, properties: { text: { type: string, enum: [a, b] } } } }\n"))) as app:
        got = app.ask(RULES + """
def bill(**data):
    answer = post("/office/raise-invoice", {"course": "c", "student": "s", "price": 5, **data})
    details = answer.body.get("details")
    return 200 if answer.status == 200 else [answer.status, details["errorCode"], [i["path"] for i in details["issues"]]]
seen = [bill(), bill(price=6), bill(student="😀😀😀"), bill(student="😀😀😀😀"), bill(lines=[{"text": "a"}, {"text": "c"}])]
title = opened(title="").status
course = opened().body["id"]
follow(POLICY)
book(course, "student", 10)
settled(POLICY)
now = status(POLICY)
return {"seen": seen, "title": title, "state": now["state"], "attempts": now["attempts"],
        "invoices": [[e["data"]["student"], e["data"]["price"]] for e in events("courses.invoice.invoice-raised")]}
""")
    no = [400, "INVALID_INPUT"]
    (where,) = got["seen"].pop(4)[2]
    assert [str(part) for part in where] == ["data", "lines", "1", "text"]
    assert got == {"seen": [200, [*no, [["data", "price"]]], 200, [*no, [["data", "student"]]]], "title": 400, "state": "running", "attempts": 0,
                   "invoices": [["s", 5], ["😀😀😀", 5], ["student", 10]]}


# blueprint-test: R10-9.stored-open-value-passes-a-policy
@both
def test_a_policy_passes_on_an_open_value_that_no_caller_could_send_today(target):
    extra, price = "    details: { type: object }\n", "    price: { type: number }\n"
    booked = "  required: [booking, course, student, price, channel]\n"
    asked, raised = "  required: [course, student, price]\npublishes: [invoice-raised]\n", (
        f"  required: [id, course, student, price]\n---\n{CORE}kind: command\nname: raise-invoice\n")
    with courses(target, edits=edited((booked, extra + booked), (price + asked, price + extra + asked), (price + raised, price + extra + raised))) as app:
        got = app.ask(RULES + """
append(BOOKED, "/enrolment/b1", {"booking": "b1", "course": "c1", "student": "s1", "price": 5, "channel": "web", "details": {"$kind": "x", "n": 2}})
follow(POLICY)
settled(POLICY)
now = status(POLICY)
return {"state": now["state"], "attempts": now["attempts"], "invoices": [e["data"]["details"] for e in events("courses.invoice.invoice-raised")]}
""")
    assert got == {"state": "running", "attempts": 0, "invoices": [{"$kind": "x", "n": 2}]}


def _named(name: str, fields: str) -> str:
    scope = f"{{ domain: lab, boundedContext: desk, aggregate: {name} }}"
    data = f"{{ type: object, properties: {{ {fields} }}, required: [{name}] }}"
    return (f"---\n{CORE}kind: aggregate\nname: {name}\nscope: {{ domain: lab, boundedContext: desk }}\n"
            f"identifiedBy: {{ source: state, field: {name} }}\nstate: {data}\n"
            f"---\n{CORE}kind: event\nname: {name}-opened\nscope: {scope}\ndata: {data}\n"
            f"---\n{CORE}kind: command\nname: open-{name}\nmetadata: {{ annotations: {{ esdm-extensions.io/lifecycle: create }} }}\nscope: {scope}\n"
            f"data: {data}\npublishes: [{name}-opened]\n")


PAIR = (DESK + _named("left", "left: { type: string }, right: { type: string }") + _named("right", "right: { type: string }")
        + f"---\n{CORE}kind: policy\nname: open-the-right\nscope: {{ domain: lab }}\ndeliveryGuarantee: at-most-once\n"
        "handles: [{ boundedContext: desk, aggregate: left, event: left-opened }]\nemits: [{ boundedContext: desk, aggregate: right, command: open-right }]\n")


# blueprint-test: R10-4.taken-subject-is-final-for-a-policy
@both
def test_a_create_of_a_policy_on_a_subject_of_somebody_else_is_refused_once(target):
    with live_app(target, model=PAIR) as app:
        got = app.ask("""
boot()
started()
POLICY = "policy_open_the_right_1"
left = lambda one, right: append("lab.left.left-opened", "/left/" + one, {"left": one, "right": right})
left("l1", "r1")
follow(POLICY)
settled(POLICY)
handle = next(s.handle for s in subscriptions() if s.id == POLICY)
for event in [e for e in store.recent(100) if e.subject == "/left/l1"]:
    handle(event)
own = len(logged("warning", "open-right"))
left("l2", "r1")
left("l3", "r3")
settled(POLICY)
now = status(POLICY)
return {"own": own, "taken": len(logged("warning", "open-right")), "state": now["state"], "attempts": now["attempts"],
        "rights": [e["data"]["right"] for e in events("lab.right.right-opened")]}
""")
    assert got == {"own": 0, "taken": 1, "state": "running", "attempts": 0, "rights": ["r1", "r3"]}


# blueprint-test: R10-10.date-time-is-stored-in-utc
@both
def test_a_date_time_of_a_caller_is_stored_in_utc_with_milliseconds(target):
    times = "    starts: { type: string, format: date-time }\n    breaks: { type: array, items: { type: string, format: date-time } }\n"
    command, event = "    minimum: { type: integer, default: 0 }\n", "    status: { type: string, default: open }\n"
    with courses(target, edits=edited((command, command + times), (event, event + times))) as app:
        got = app.ask(RULES + """
codes = [code(opened(starts=starts, breaks=breaks)) for starts, breaks in (
    ("2026-01-01T00:30:00+02:00", ["2026-06-01T12:00:00.1239Z"]), ("2026-01-01T00:30:00", []), ("2026-02-30T00:30:00Z", []))]
return {"codes": codes, "stored": [[e["data"]["starts"], e["data"]["breaks"]] for e in events()]}
""")
    assert got == {"codes": [200, "400 INVALID_INPUT", "400 INVALID_INPUT"], "stored": [["2025-12-31T22:30:00.000Z", ["2026-06-01T12:00:00.123Z"]]]}


# blueprint-test: R10-11.twenty-bookings-on-twenty-seats
@both
def test_twenty_bookings_at_once_on_twenty_free_seats_are_all_accepted(target):
    with courses(target) as app:
        got = app.ask(RULES + """
course = opened(seats=20).body["id"]
codes = [code(answer) for answer in together(*[lambda n=n: book(course, f"s{n}") for n in range(20)])]
return {"codes": sorted(set(codes)), "stored": len(events(BOOKED)), "next": code(book(course, "late"))}
""")
    assert got == {"codes": [200], "stored": 20, "next": "409 INVARIANT_VIOLATION no-more-students-than-seats"}


# blueprint-test: R10-12.one-read-for-all-boundaries
@both
def test_a_command_that_touches_three_boundaries_reads_the_event_store_once(target):
    with courses(target) as app:
        got = app.ask(RULES + """
course = opened().body["id"]
reads = []
for name in ("head", "query"):
    def counted(*args, _name=name, _real=getattr(store, name), **named):
        reads.append(_name)
        return _real(*args, **named)
    setattr(store, name, counted)
return {"code": code(book(course, "s1")), "reads": sorted(reads)}
""")
    assert got == {"code": 200, "reads": ["head", "query"]}


# blueprint-test: R10-15.every-character-of-a-key-is-data
@both
def test_every_character_of_a_key_is_data(target):
    keys = ['a" || true || "@x', "a\\@x", 'a\\"@x', 'a\\\\"@x', "a'@x", "a\n@x", "a\r@x", "a\t@x", "a\u0001@x", "a\b\f@x", "a\\n@x", "a\\u0041@x",
            "aA@x", "a${x}%_@x", "ü@x", "ü@x", "\U0001f600@x", "a @x"]
    with live_app(target, "users") as app:
        got = app.ask("""
boot()
started()
def register(email):
    answer = post("/identity/register-user", {"email": email, "name": "N"})
    return answer.status if answer.status == 200 else answer.body["details"]["errorCode"]
register("first@x")
return {"seen": [[register(email), register(email)] for email in input], "stored": [e["data"]["email"] for e in events()][1:]}
""", keys)
    assert got == {"seen": [[200, "INVARIANT_VIOLATION"]] * len(keys), "stored": keys}


# blueprint-test: R10-16.unknown-path-has-the-envelope
@both
def test_an_unknown_path_and_a_route_that_is_switched_off_answer_not_found(target):
    with courses(target) as app:
        got = app.ask(READY + """
answers = [get("/"), get("/no/such"), get("/_dev/catalog"), get("/_dev/events"), get("/enrolment/open-course"), post("/enrolment/no-such", {})]
return [[a.status, a.body, a.headers["content-type"].split(";")[0]] for a in answers]
""")
    body = {"error": "NOT_FOUND", "message": "There is nothing at this path", "details": {"errorCode": "NOT_FOUND"}}
    assert got == [[404, body, "application/json"]] * 6


# blueprint-test: R10-22.added-column-disturbs-no-running-app
@on_postgres
def test_a_column_that_is_added_disturbs_no_running_app(target):
    with live_app(target, "todo") as app:
        got = app.ask("""
import psycopg
boot()
ensure()
handled = []
subscribe(handle=lambda event: handled.append(event.subject))
for n in range(60):
    append("test.row.a", f"/row/{n}")
reads = lambda: together(*[lambda n=n: store.load(f"/row/{n}").version for n in range(60)])
for _ in range(12):  # often enough that every connection has prepared the statement
    before = reads()
with psycopg.connect(store.conninfo(), autocommit=True) as sql:
    sql.execute("ALTER TABLE eventstore ADD COLUMN later text")
after = reads()
append("test.row.a", "/row/late")
arrived = until(lambda: "/row/late" in handled)
return {"reads": after == before, "arrived": bool(arrived), "state": status()["state"],
        "noise": [line["message"] for line in logs if line["level"] in ("warning", "error", "critical")]}
""")
    assert got == {"reads": True, "arrived": True, "state": "running", "noise": []}


# blueprint-test: R10-23.parameter-name-is-plain-text
@both
def test_the_name_of_a_parameter_is_plain_text(target):
    names = ["__proto__", "constructor", "branch[]", "branch[$ne]", "branch.x", "$where", ""]
    with live_app(target, "directory", events=False) as app:
        got = app.ask("""
from urllib.parse import quote
boot()
answers = [get(f"/listing/find-companies?{quote(name, safe='')}=ML") for name in input]
return [[a.status, (a.body.get("details") or {}).get("errorCode"), (a.body.get("details") or {}).get("parameter")] for a in answers]
""", names)
    assert got == [[400, "UNKNOWN_PARAMETER", name] for name in names]
