"""What the proposals promise beyond one event of one aggregate, on real stores: the example app `courses`."""

from __future__ import annotations

import functools

from live import both, live_app

MODEL = "model/courses.esdm.yaml"
courses = functools.partial(live_app, example="courses")


def edited(*pairs: tuple[str, str]) -> list[dict]:
    return [{"file": MODEL, "from": old, "to": new} for old, new in pairs]


READY = """
POLICY = "policy_bill_and_tell_1"
short = lambda kind: kind.split(".")[-1]
types = lambda: [short(e["type"]) for e in events()]
opened = lambda **data: post("/enrolment/open-course", {"title": "Yoga", "seats": 5, "minimum": 1, **data})
book = lambda course, student, price=10: post("/enrolment/book-seat", {"course": course, "student": student, "price": price})
guest = lambda course, student, **data: post("/enrolment/book-guest", {"course": course, "student": student, **data})
told = lambda answer: [answer.status, answer.body.get("message"), answer.body.get("details")]
rows = lambda path: get(path).body["items"]
boot()
started()
"""


def refusal(command: str, invariant: str, **more) -> dict:
    return {"errorCode": "INVARIANT_VIOLATION", "command": command, "invariant": invariant, **more}


# blueprint-test: R9-1.several-events-are-one-write
@both
def test_a_command_stores_all_its_events_in_one_write_or_none(target):
    with courses(target) as app:
        got = app.ask(READY + """
one = opened().body["id"]
writes = []
on_store(append=lambda subject, events, preconditions: writes.append([short(e.type) for e in events]))
refused = post("/enrolment/close-course", {"id": one, "minimum": 99}).status
before = types()
closed = post("/enrolment/close-course", {"id": one, "minimum": 3}).status
return {"refused": refused, "before": before, "closed": closed, "after": [[short(e["type"]), {**e["data"], "id": e["data"]["id"] == one}] for e in events()[1:]],
        "writes": writes}
""")
    assert got == {"refused": 409, "before": ["course-opened"], "closed": 200, "writes": [["minimum-changed", "course-closed"]],
                   "after": [["minimum-changed", {"id": True, "minimum": 3}], ["course-closed", {"id": True, "status": "closed"}]]}


# blueprint-test: R9-1.only-the-last-event-deletes
@both
def test_of_the_events_of_a_delete_only_the_last_one_deletes(target):
    with courses(target, edits=edited(("esdm-extensions.io/lifecycle: mutate", "esdm-extensions.io/lifecycle: delete"))) as app:
        got = app.ask(READY + """
follow("courses_1")
one = opened().body["id"]
post("/enrolment/change-minimum", {"id": one, "minimum": 2})
settled("courses_1")
changed = [row["minimum"] for row in rows("/enrolment/list-courses")]
post("/enrolment/close-course", {"id": one, "minimum": 3})
settled("courses_1")
return {"changed": changed, "closed": rows("/enrolment/list-courses")}
""")
    assert got == {"changed": [2], "closed": []}


# blueprint-test: R9-2.broken-invariant-stores-nothing
@both
def test_a_command_that_breaks_an_invariant_of_its_aggregate_is_refused(target):
    with courses(target) as app:
        got = app.ask(READY + """
seen = [told(opened(seats=0, minimum=0)), told(opened(seats=0, minimum=5))]
one = opened().body["id"]
seen.append(told(post("/enrolment/change-minimum", {"id": one, "minimum": 6})))
edge = post("/enrolment/change-minimum", {"id": one, "minimum": 5}).status
return {"seen": seen, "edge": edge, "types": types()}
""")
    none = [409, "open-course breaks a-course-has-seats", refusal("open-course", "a-course-has-seats")]
    assert got == {"seen": [none, none, [409, "change-minimum breaks the-minimum-fits-the-seats",
                                         refusal("change-minimum", "the-minimum-fits-the-seats")]],
                   "edge": 200, "types": ["course-opened", "minimum-changed"]}


# blueprint-test: R9-2.null-does-not-hold
@both
def test_an_invariant_that_gives_null_is_broken(target):
    with courses(target, edits=edited(("rule: seats >= 1", "rule: details.rooms >= 1"))) as app:
        got = app.ask(READY + """
return [told(opened())[2], opened(details={}).status, opened(details={"rooms": 1}).status]
""")
    assert got == [refusal("open-course", "a-course-has-seats"), 409, 200]


# blueprint-test: R9-2.lost-race-judges-again
@both
def test_after_a_lost_race_the_invariants_are_judged_on_the_new_state(target):
    with courses(target) as app:
        got = app.ask(READY + """
one = opened().body["id"]
rival = [True]
def before(subject, events, preconditions):
    if rival.pop() if rival else False:
        append("courses.course.course-opened", "/course/" + one, {"id": one, "title": "Yoga", "seats": 2, "minimum": 0, "status": "open"})
on_store(append=before)
return {"answer": told(post("/enrolment/change-minimum", {"id": one, "minimum": 4})), "types": types()}
""")
    assert got == {"answer": [409, "change-minimum breaks the-minimum-fits-the-seats", refusal("change-minimum", "the-minimum-fits-the-seats")],
                   "types": ["course-opened", "course-opened"]}


# blueprint-test: R9-2.stored-events-are-not-judged
@both
def test_events_that_break_a_newer_invariant_stay_readable(target):
    with courses(target) as app:
        got = app.ask(READY + """
append("courses.course.course-opened", "/course/old", {"id": "old", "title": "Old", "seats": 1, "minimum": 9, "status": "open"})
follow("courses_1")
settled("courses_1")
now = status("courses_1")
row = [r["minimum"] for r in rows("/enrolment/list-courses")]
still = post("/enrolment/change-details", {"id": "old", "details": {}}).body["details"]["invariant"]
mended = post("/enrolment/change-minimum", {"id": "old", "minimum": 1}).status
return {"state": now["state"], "attempts": now["attempts"], "row": row, "still": still, "mended": mended}
""")
    assert got == {"state": "running", "attempts": 0, "row": [9], "still": "the-minimum-fits-the-seats", "mended": 200}


# blueprint-test: R9-3.every-event-sends-every-command
@both
def test_each_event_of_a_policy_sends_each_of_its_commands_in_order(target):
    with courses(target) as app:
        got = app.ask(READY + """
course = opened().body["id"]
follow(POLICY)
book(course, "s1", 10)
guest(course, "s2", price=20)
until(lambda: len(events()) == 7)
settled(POLICY)
every = events()
ids = {e["data"]["student"]: e["id"] for e in every if e["type"].endswith("-booked")}
return sorted([e["data"]["student"], short(e["type"]), e["data"].get("price"),
               e["causation"] == f"{POLICY}:{ids[e['data']['student']]}:{0 if e['type'].endswith('raised') else 1}"]
              for e in every if e["causation"] is not None)
""")
    assert got == [["s1", "invoice-raised", 10, True], ["s1", "notice-written", None, True],
                   ["s2", "invoice-raised", 20, True], ["s2", "notice-written", None, True]]


CHEAP = ("name: invoice\nscope: { domain: courses, boundedContext: office }\n",
         "name: invoice\nmetadata: { annotations: { esdm-extensions.io/lang: feel } }\n"
         "scope: { domain: courses, boundedContext: office }\ninvariants: [{ name: cheap, rule: price < 100 }]\n")


# blueprint-test: R9-3.refused-command-does-not-stop-the-next
@both
def test_a_refused_command_of_a_policy_does_not_stop_the_next_one(target):
    with courses(target, edits=edited(CHEAP)) as app:
        got = app.ask(READY + """
course = opened().body["id"]
follow(POLICY)
book(course, "s1", 500)
settled(POLICY)
now = status(POLICY)
return {"state": now["state"], "attempts": now["attempts"], "types": types()[2:], "warned": len(logged("warning", "raise-invoice", "cheap"))}
""")
    assert got == {"state": "running", "attempts": 0, "types": ["notice-written"], "warned": 1}


FAILS_TWICE = """
failures = [1, 1]
def before(name, data):
    if name == "add-notice" and failures:
        failures.pop()
        raise RuntimeError("no")
on_command(before)
record_pauses()
"""


# blueprint-test: R9-3.retry-sends-only-what-is-missing
@both
def test_a_retry_of_a_policy_repeats_no_command_that_took_effect(target):
    with courses(target) as app:
        got = app.ask(READY + 'course = opened().body["id"]\n' + FAILS_TWICE + """
follow(POLICY)
book(course, "s1")
until(lambda: len(events()) == 4)
settled(POLICY)
return {"types": types()[2:], "state": status(POLICY)["state"], "failed": not failures}
""")
    assert got == {"types": ["invoice-raised", "notice-written"], "state": "running", "failed": True}


# blueprint-test: R10-7.refused-command-before-a-failing-one
@both
def test_a_refused_command_stays_done_while_the_next_one_fails(target):
    with courses(target, edits=edited(CHEAP)) as app:
        got = app.ask(READY + 'course = opened().body["id"]\n' + FAILS_TWICE + """
follow(POLICY)
book(course, "s1", 500)
until(lambda: len(events()) == 3)
settled(POLICY)
now = status(POLICY)
return {"types": types()[2:], "state": now["state"], "attempts": now["attempts"], "failed": not failures}
""")
    assert got == {"types": ["notice-written"], "state": "running", "attempts": 0, "failed": True}


# blueprint-test: R9-18.field-nothing-gives-has-its-default
@both
def test_a_command_field_that_nothing_gives_takes_the_default_of_its_schema(target):
    with courses(target) as app:
        got = app.ask(READY + """
course = opened().body["id"]
follow(POLICY)
book(course, "s1")
settled(POLICY)
return [e["data"]["text"] for e in events("courses.notice.notice-written")]
""")
    assert got == ["Your seat is paid for."]


CORE = "apiVersion: schema.esdm.io/core/v1\n"


def _side(name: str, key: str, other: str) -> str:
    scope = f"{{ domain: lab, boundedContext: desk, aggregate: {name} }}"
    ids = f"{key}: {{ type: string }}"
    return f"""---
{CORE}kind: aggregate
name: {name}
scope: {{ domain: lab, boundedContext: desk }}
identifiedBy: {{ source: state, field: {key} }}
state: {{ type: object, properties: {{ {ids}, {other}: {{ type: string }} }}, required: [{key}] }}
---
{CORE}kind: event
name: {name}-opened
scope: {scope}
data: {{ type: object, properties: {{ {ids}, {other}: {{ type: string }} }}, required: [{key}, {other}] }}
---
{CORE}kind: command
name: open-{name}
scope: {scope}
data: {{ type: object, properties: {{ {other}: {{ type: string }} }}, required: [{other}] }}
publishes: [{name}-opened]
---
{CORE}kind: event
name: {name}-marked
scope: {scope}
data: {{ type: object, properties: {{ {ids} }}, required: [{key}] }}
---
{CORE}kind: command
name: mark-{name}
scope: {scope}
data: {{ type: object, properties: {{ {ids} }}, required: [{key}] }}
publishes: [{name}-marked]
"""


DESK = f"""{CORE}kind: domain
name: lab
---
{CORE}kind: bounded-context
name: desk
scope: {{ domain: lab }}
"""
TWO_TARGETS = DESK + _side("left", "id", "right") + _side("right", "right", "note") + f"""---
{CORE}kind: policy
name: mark-both
scope: {{ domain: lab }}
deliveryGuarantee: at-most-once
handles: [{{ boundedContext: desk, aggregate: left, event: left-opened }}]
emits:
  - {{ boundedContext: desk, aggregate: left, command: mark-left }}
  - {{ boundedContext: desk, aggregate: right, command: mark-right }}
"""


# blueprint-test: R9-17.several-targets-have-one-lane
@both
def test_a_policy_that_acts_on_several_aggregates_takes_its_events_one_by_one(target):
    with live_app(target, model=TWO_TARGETS) as app:
        got = app.ask("""
boot()
started()
go, begun = threading.Event(), []
def before(name, data):
    begun.append(data.get("id") or data.get("right"))
    if len(begun) == 1:
        go.wait()
    return {}
record_commands(before)
for n in (1, 2):
    append("lab.left.left-opened", f"/left/l{n}", {"id": f"l{n}", "right": "r"})
follow("policy_mark_both_1")
until(lambda: begun)
wait(300)
before_ = list(begun)
go.set()
until(lambda: len(begun) == 4)
return {"before": before_, "begun": begun}
""")
    assert got == {"before": ["l1"], "begun": ["l1", "r", "l2", "r"]}


# blueprint-test: R9-4.false-constraint-ends-the-reaction
@both
def test_a_policy_does_nothing_for_an_event_its_constraint_does_not_hold_for(target):
    with courses(target) as app:
        got = app.ask(READY + """
course = opened().body["id"]
follow(POLICY)
book(course, "s1", 0)
settled(POLICY)
book(course, "s2", 1)
until(lambda: len(events()) == 5)
settled(POLICY)
now, free = status(POLICY), events("courses.enrolment.seat-booked")[0]
return {"state": now["state"], "attempts": now["attempts"], "billed": [e["data"]["student"] for e in events("courses.invoice.invoice-raised")],
        "end": position(POLICY) == store.head(),
        "lines": [free["id"] in line["message"] for line in logged("info", "only-paid-seats")]}
""")
    assert got == {"state": "running", "attempts": 0, "billed": ["s2"], "end": True, "lines": [True]}


# blueprint-test: R9-4.null-does-not-hold
@both
def test_a_constraint_of_a_policy_that_gives_null_does_not_hold(target):
    with courses(target, edits=edited(("    price: { type: number, default: 0 }\n  required: [booking, course, student, price]",
                                       "    price: { type: number }\n  required: [booking, course, student]"))) as app:
        got = app.ask(READY + """
course = opened().body["id"]
follow(POLICY)
guest(course, "s1")
settled(POLICY)
return {"attempts": status(POLICY)["attempts"], "types": types(), "lines": len(logged("info", "only-paid-seats"))}
""")
    assert got == {"attempts": 0, "types": ["course-opened", "guest-booked"], "lines": 1}


# blueprint-test: R9-5.bound-command-writes-its-own-stream
@both
def test_a_command_bound_to_a_boundary_writes_a_stream_of_its_own(target):
    with courses(target) as app:
        got = app.ask(READY + """
course = opened().body["id"]
answer = book(course, "s1")
(event,) = events("courses.enrolment.seat-booked")
data = {**event["data"], "booking": event["data"]["booking"] == answer.body["id"], "course": event["data"]["course"] == course}
return {"status": answer.status, "keys": list(answer.body), "subject": event["subject"] == "/enrolment/" + answer.body["id"], "data": data,
        "unknown": told(book("nobody", "s1")), "twice": told(book(course, "s1"))[2], "stored": len(events())}
""")
    assert got == {
        "status": 200, "keys": ["id"], "subject": True, "data": {"booking": True, "course": True, "student": "s1", "price": 10, "channel": "web"},
        "unknown": [409, "book-seat breaks the-course-exists of booking", refusal("book-seat", "the-course-exists", boundary="booking")],
        "twice": refusal("book-seat", "one-seat-at-a-time", boundary="one-seat-per-student"), "stored": 2}


# blueprint-test: R9-5.last-seat-goes-to-one-of-eight
@both
def test_of_eight_bookings_at_once_for_the_last_seat_one_is_stored(target):
    with courses(target) as app:
        got = app.ask(READY + """
course = opened(seats=1).body["id"]
first, ready = threading.local(), threading.Barrier(8)
def hold(subject, events, preconditions):
    if not getattr(first, "over", False):
        first.over = True
        ready.wait(30)
on_store(append=hold)
answers = together(*[lambda n=n: book(course, f"s{n}") if n % 2 else guest(course, f"s{n}") for n in range(8)])
lost = {f'{a.status} {(a.body.get("details") or {}).get("errorCode")}' for a in answers if a.status != 200}
return {"won": sum(a.status == 200 for a in answers), "other": sorted(lost - {"409 INVARIANT_VIOLATION", "409 CONCURRENT_WRITE"}), "stored": len(events())}
""")
    assert got == {"won": 1, "other": [], "stored": 2}


# blueprint-test: R9-6.each-free-standing-event-inserts-its-row
@both
def test_every_free_standing_event_inserts_a_row_of_its_own(target):
    with courses(target) as app:
        got = app.ask(READY + """
follow("bookings_1")
course = opened().body["id"]
ids = {"s1": guest(course, "s1").body["id"], "s2": book(course, "s2").body["id"]}
settled("bookings_1")
return sorted([r["student"], r["booking"] == ids[r["student"]]] for r in rows("/enrolment/list-bookings"))
""")
    assert got == [["s1", True], ["s2", True]]


# blueprint-test: R9-7.console-routes-need-the-switch
@both
def test_the_console_routes_and_their_headers_need_the_switch(target):
    body = READY + """
origin = {"origin": "https://console.example.org"}
seen = [get(f"/_dev/{path}", origin).status for path in ("catalog", "events", "bpmn")]
listed = get("/enrolment/list-courses", origin)
return {"seen": seen, "open": listed.headers.get("access-control-allow-origin"), "list": listed.status}
"""
    with courses(target) as app:
        app.env.pop("DEV_CONSOLE", None)
        for value in (None, "", "1", "TRUE", "true "):
            got = app.ask(body, env={} if value is None else {"DEV_CONSOLE": value})
            assert got == {"seen": [404] * 3, "open": None, "list": 200}, value
        assert app.ask(body, env={"DEV_CONSOLE": "true"}) == {"seen": [200] * 3, "open": "*", "list": 200}


# blueprint-test: R9-8.ready-once-the-worker-has-started
@both
def test_the_app_is_ready_once_the_worker_has_started(target):
    with courses(target) as app:
        got = app.ask("""
def ready():
    answer = get("/health/ready")
    return [answer.status, (answer.body.get("details") or {}).get("errorCode") or answer.body, answer.headers.get("retry-after")]
boot("api")
seen = [ready()]
readiness.upgrade_rows()
seen.append(ready())
started()
return [*seen, ready()]
""")
    assert got == [[503, "STARTING", "1"], [503, "STARTING", "1"], [200, {"ready": True}, None]]


NEEDS_A_CITY = """apiVersion: schema.esdm.io/core/v1
kind: query
name: companies-of-a-city
metadata: { annotations: { esdm-extensions.io/lang: feel } }
scope: { domain: directory, boundedContext: listing }
readModel: companies
paradigm: search-index
parameters: { type: object, properties: { city: { type: string } }, required: [city] }
constraints: [{ name: in-the-city, rule: row.city = city }]
result: { type: array, items: { type: object } }
---
"""


# blueprint-test: R9-10.catalog-has-the-shape-of-the-proposal
@both
def test_the_catalog_has_the_search_part_the_row_key_and_the_first_free_list(target):
    # a query before it needs a parameter, so it does not feed the table
    first = "# Proposal 0008 gives the filters, the sort and the pages; proposal 0009 adds q, near and the\n"
    edits = [{"file": "model/directory.esdm.yaml", "from": first, "to": NEEDS_A_CITY + first}]
    with live_app(target, "0009-search-index", events=False, env={"DEV_CONSOLE": "true"}, edits=edits) as app:
        got = app.ask("""
boot()
(context,) = get("/_dev/catalog").body["contexts"]
needs, search, tuned = context["queries"]
return {"needs": [p["name"] for p in needs["params"] if p["required"]], "search": search["search"], "tuned": tuned["search"]["settings"],
        "lists": [[m["listPath"], [c["name"] for c in m["columns"] if c["identity"]]] for m in context["readModels"]]}
""")
    weights = {"name": 3, "branchTitles": 1.5, "city": 1, "description": 1}
    assert got == {
        "needs": ["city"],
        "search": {"fields": [{"name": name, "weight": weight} for name, weight in weights.items()],
                   "settings": {"search-prefix": 3, "search-typos": [5, 9], "search-second-spelling": True, "search-synonyms": [],
                                "search-stemming": "off", "search-prefixes": None},
                   "facets": ["district", "branchCodes"], "near": True},
        "tuned": {"search-prefix": 4, "search-typos": [4, 8], "search-second-spelling": False, "search-synonyms": [["zerspanung", ["fraesen", "drehen"]]],
                  "search-stemming": "light", "search-prefixes": ["branchTitles"]},
        "lists": [["/listing/find-companies", ["id"]], ["/listing/find-companies-tuned", ["id"]]]}


OPEN = [
    {},
    {"a": {"b": {"c": [1, [2, [3]], {"d": None}]}}, "e": [], "f": "", "g": None},
    {"whole": [0, -5, 2147483648, 9007199254740991], "decimal": [1.5, 0.1, 1e-7, 12345.678901]},
    {"a.b": 1, "c": {"d.e": {"f": 2}}, ".": 3, "": 4, "x$y": 5},
    {"_id": 1, "_position": 5, "revision": "x", "snake_case": 1, "camelCase": 2, "n": {"_id": 2}},
    {"text": "$title", "list": ["$$ROOT"], "date": "2020-01-01T00:00:00Z", "ü\n": "😀"},
    {"10": "a", "2": "b", "constructor": 1, "toString": 2, "length": 3},
]


# blueprint-test: R9-12.open-value-travels-unchanged
@both
def test_an_open_value_comes_back_as_it_was_sent(target):
    with courses(target) as app:
        got = app.ask(READY + """
follow("courses_1")
seen = []
details_of = lambda one: next(r["details"] for r in rows("/enrolment/list-courses?pageSize=200") if r["id"] == one)
for details in input:
    one = opened(details=details).body["id"]
    other = opened(details={"old": {"left": 1}}).body["id"]
    post("/enrolment/change-details", {"id": other, "details": details})
    settled("courses_1")
    stored = [e["data"]["details"] for e in events() if e["data"]["id"] in (one, other) and "old" not in e["data"]["details"]]
    seen.append([details_of(one), details_of(other), *stored])
return seen
""", OPEN)
    assert got == [[value] * 4 for value in OPEN]


# blueprint-test: R9-12.open-value-that-cannot-be-kept-is-refused
@both
def test_a_key_or_a_number_the_family_cannot_keep_is_refused_at_the_command(target):
    with courses(target) as app:
        got = app.ask(READY + """
one, seen = opened().body["id"], []
for details in ('{"$set":{"a":1}}', '{"a":[{"$ref":"x"}]}', '{"a":{"__proto__":{"b":1}}}', '{"_bsontype":"ObjectId"}', '{"n":9007199254740993}', '{"n":[1e300]}'):
    for path, rest in (("open-course", '"title":"T","seats":5,"minimum":1'), ("change-details", f'"id":"{one}"')):
        answer = post("/enrolment/" + path, "{" + rest + ',"details":' + details + "}")
        seen.append([answer.status, answer.body["details"]["errorCode"], [i["path"] for i in answer.body["details"].get("issues", [])]])
return {"seen": seen, "stored": len(events())}
""")
    assert got == {"seen": [[400, "INVALID_INPUT", [["data", "details"]]]] * 12, "stored": 1}


# blueprint-test: R9-12.stored-open-value-is-not-refused
@both
def test_a_stored_event_with_such_a_key_is_projected(target):
    with courses(target) as app:
        got = app.ask(READY + """
append("courses.course.course-opened", "/course/old",
       {"id": "old", "title": "Old", "seats": 5, "minimum": 1, "status": "open", "details": {"$kind": "x"}})
follow("courses_1")
settled("courses_1")
now = status("courses_1")
return {"state": now["state"], "attempts": now["attempts"], "row": [[r["id"], r["details"]] for r in rows("/enrolment/list-courses")],
        "next": post("/enrolment/change-minimum", {"id": "old", "minimum": 2}).status}
""")
    assert got == {"state": "running", "attempts": 0, "row": [["old", {"$kind": "x"}]], "next": 200}


# blueprint-test: R9-13.half-a-character-is-refused
@both
def test_half_a_character_in_a_body_is_refused(target):
    with courses(target) as app:
        got = app.ask(READY + r"""
bodies = ('{"title":"\\ud800","seats":5}', '{"title":"T","seats":5,"details":{"a":["\\udc00x"]}}', '{"title":"T","seats":5,"details":{"\\ud800":1}}')
answers = [post("/enrolment/open-course", body) for body in bodies]
whole = post("/enrolment/open-course", '{"title":"\\ud83d\\ude00","seats":5}').status
return {"seen": [[a.status, a.body["details"]["errorCode"]] for a in answers], "whole": whole, "titles": [e["data"]["title"] for e in events()]}
""".replace("\\\\u", "\\\\u"))
    assert all(answer in ([400, "INVALID_INPUT"], [400, "INVALID_BODY"]) for answer in got.pop("seen"))
    assert got == {"whole": 200, "titles": ["😀"]}


# blueprint-test: R9-15.event-default-stands-in
@both
def test_an_event_field_takes_its_default_where_the_command_leaves_the_field_out(target):
    with courses(target) as app:
        got = app.ask(READY + """
course = opened().body["id"]
codes = [guest(course, "s1").status, guest(course, "s2", price=7).status]
return {"codes": codes, "prices": [e["data"]["price"] for e in events("courses.enrolment.guest-booked")]}
""")
    assert got == {"codes": [200, 200], "prices": [0, 7]}


# blueprint-test: R9-15.event-takes-a-field-of-the-state
@both
def test_an_event_field_the_command_has_not_comes_from_the_state(target):
    closed = "    status: { type: string, default: closed }\n"
    with courses(target, edits=edited((closed + "  required: [id, status]", closed + "    title: { type: string }\n    details: { type: object }\n"
                                       "  required: [id, status, title]"))) as app:
        got = app.ask(READY + """
one = opened().body["id"]
post("/enrolment/close-course", {"id": one, "minimum": 1})
(event,) = events("courses.course.course-closed")
return {k: v for k, v in event["data"].items() if k != "id"}
""")
    assert got == {"status": "closed", "title": "Yoga"}


POLICY = "kind: policy\nname: bill-and-tell\n"
ONE_INVOICE = f"""kind: dynamic-consistency-boundary
name: one-invoice-per-student
metadata: {{ annotations: {{ esdm-extensions.io/lang: feel }} }}
scope: {{ domain: courses, boundedContext: office }}
identifiedBy:
  - {{ name: student, source: command-payload, field: student }}
consults:
  - {{ boundedContext: office, aggregate: invoice, event: invoice-raised, criteria: event.student = student }}
invariants:
  - {{ name: only-one, rule: count(events) <= 1 }}
---
{CORE}{POLICY}"""


# blueprint-test: R9-16.repeated-create-is-recognised-first
@both
def test_a_create_that_a_reaction_repeats_is_recognised_before_its_boundary_is_judged(target):
    with courses(target, edits=edited((POLICY, ONE_INVOICE))) as app:
        got = app.ask(READY + """
course = opened().body["id"]
handle = next(s.handle for s in subscriptions() if s.id == POLICY)
def handled(one):
    for event in [e for e in store.recent(100) if e.subject == "/enrolment/" + one]:
        handle(event)
one = book(course, "s1").body["id"]
handled(one)
handled(one)
repeated = len(logged("warning", "raise-invoice"))
post("/enrolment/release-seat", {"course": course, "student": "s1"})
handled(book(course, "s1").body["id"])
return {"repeated": repeated, "second": len(logged("warning", "raise-invoice")), "invoices": len(events("courses.invoice.invoice-raised")),
        "notices": len(events("courses.notice.notice-written"))}
""")
    assert got == {"repeated": 0, "second": 1, "invoices": 1, "notices": 2}
