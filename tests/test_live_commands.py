"""The command routes of a generated app: ids, bodies, correlation, races and telemetry, on real stores."""

from __future__ import annotations

import re

from family_app import ESDB
from live import both, live_app

UUID_V7 = re.compile("[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")

LIST = """
boot()
started()
def list_company(body, headers=None):
    told = post("/listing/list-company", body, headers)
    details = told.body.get("details") or {}
    return SimpleNamespace(status=told.status, error=told.body.get("error"), code=details.get("errorCode"), id=told.body.get("id"),
                           message=told.body.get("message"), issues=[i["path"] for i in details["issues"]] if "issues" in details else None)
firm = {"name": "Firma", "email": "firma@example.org"}
"""


# blueprint-test: R3-1.unsafe-create-id-never-reaches-the-store
@both
def test_an_unsafe_id_on_a_create_is_refused_before_the_store_is_asked(target):
    with live_app(target, "external-systems") as app:
        got = app.ask(LIST + """
calls = []
on_store(append=lambda *_: calls.append("append"), load=lambda _: calls.append("load"))
seen = []
for one in ("a.1", "a~1", "..", "a:1"):
    told = list_company({"id": one, **firm})
    seen.append([told.status, told.code, len(calls)])
good = list_company({"id": "A-b_9", **firm})
return {"seen": seen, "good": [good.status, good.id, len(calls) > 0]}
""")
    assert got == {"seen": [[400, "INVALID_ID", 0]] * 4, "good": [200, "A-b_9", True]}


# blueprint-test: R3-1.unsafe-mutate-id-is-an-unknown-subject
@both
def test_an_unsafe_id_on_a_mutate_is_an_unknown_subject(target):
    with live_app(target, "orders") as app:
        got = app.ask("""
boot()
started()
told = post("/orders/pay-order", {"id": "a.1", "paidAmount": 5})
return [told.status, told.body["details"]["errorCode"], len(events())]
""")
    assert got == [409, "ILLEGAL_TRANSITION", 0]


# blueprint-test: R4-2.wrong-typed-id-on-a-create-is-invalid-id
@both
def test_an_id_that_is_no_text_is_invalid_id_on_a_create(target):
    with live_app(target, "external-systems") as app:
        got = app.ask(LIST + """
told = [list_company({"id": one, **firm}) for one in (7, True, {"x": 1}, None)]
return {"seen": [[t.status, t.code] for t in told], "stored": len(events())}
""")
    assert got == {"seen": [[400, "INVALID_ID"]] * 4, "stored": 0}


# blueprint-test: R4-2.absent-required-id-names-its-field
@both
def test_an_absent_id_that_the_model_requires_names_its_field(target):
    with live_app(target, "external-systems") as app:
        got = app.ask(LIST + """
told = list_company(firm)
return {"status": told.status, "code": told.code, "named": ["data", "id"] in told.issues, "stored": len(events())}
""")
    assert got == {"status": 400, "code": "INVALID_INPUT", "named": True, "stored": 0}


OPEN_ID = [{"file": "model/storefront.esdm.yaml", "from": "required: [id, name, email]\npublishes: [listed]",
            "to": "required: [name, email]\npublishes: [listed]"}]


# blueprint-test: R4-2.absent-optional-id-is-minted
@both
def test_an_absent_id_that_the_model_leaves_open_is_minted_and_a_null_is_refused(target):
    with live_app(target, "external-systems", edits=OPEN_ID) as app:
        got = app.ask(LIST + """
minted, refused = list_company(firm), list_company({**firm, "id": None})
return {"status": minted.status, "id": minted.id, "refused": [refused.status, refused.code]}
""")
    assert UUID_V7.fullmatch(got["id"]), got
    assert (got["status"], got["refused"]) == (200, [400, "INVALID_ID"])


# blueprint-test: R4-2.wrong-typed-id-on-a-mutate-is-an-unknown-subject
@both
def test_an_id_that_is_no_text_is_an_unknown_subject_on_a_mutate(target):
    with live_app(target, "orders") as app:
        got = app.ask("""
boot()
started()
told = [post("/orders/pay-order", {**one, "paidAmount": 5}) for one in ({"id": 7}, {"id": None}, {}, {"id": "gone-1"})]
return [[t.status, t.body["details"]["errorCode"]] for t in told]
""")
    unknown = [409, "ILLEGAL_TRANSITION"]
    assert got == [unknown, unknown, [400, "INVALID_INPUT"], unknown]


# blueprint-test: R4-3.invalid-id-message-names-the-alphabet
@both
def test_the_invalid_id_message_names_the_alphabet(target):
    with live_app(target, "external-systems") as app:
        got = app.ask(LIST + """
told = list_company({"id": "a.1", **firm})
return [told.status, told.message]
""")
    assert got == [400, "The id may only hold ASCII letters, digits, underscore and hyphen"]


# blueprint-test: R4-5.empty-or-non-json-body-is-invalid-body
@both
def test_an_empty_or_broken_body_is_invalid_body(target):
    with live_app(target, "external-systems") as app:
        got = app.ask(LIST + """
told = [list_company(body) for body in ("", "firm(")]
return {"seen": [[t.status, t.error, t.code, t.issues] for t in told], "stored": len(events())}
""")
    assert got == {"seen": [[400, "INVALID_INPUT", "INVALID_BODY", None]] * 2, "stored": 0}


# blueprint-test: R7-4.nul-in-a-text-is-refused-before-the-store
@both
def test_a_text_with_a_nul_is_a_400_wherever_it_stands_in_the_body(target):
    with live_app(target, "external-systems") as app:
        got = app.ask(LIST + """
bad = "a" + chr(0) + "b"
told = [list_company({"id": "n1", **firm, **extra}) for extra in ({"name": bad}, {"branchCodes": ["x", bad]})]
return {"seen": [[t.status, t.error, t.code] for t in told], "stored": len(events())}
""")
    assert got == {"seen": [[400, "INVALID_INPUT", "INVALID_INPUT"]] * 2, "stored": 0}


# blueprint-test: R8-8.deep-body-is-invalid-input
@both
def test_a_body_nested_too_deep_is_invalid_input(target):
    with live_app(target, "external-systems") as app:
        got = app.ask(LIST + """
def nested(levels, field="extra"):
    return f'{{"id":"d-{levels}","name":"n","email":"e@x","{field}":' + "[" * (levels - 1) + "]" * (levels - 1) + "}"
bodies = [nested(100), nested(101), nested(50_000), nested(50_000, "id"), "[" * 50_000 + "]" * 50_000]
told = [list_company(body) for body in bodies]
return {"seen": [[t.status < 300, t.code] for t in told], "stored": len(events())}
""")
    assert got == {"seen": [[True, None], *[[False, "INVALID_INPUT"]] * 4], "stored": 1}


# blueprint-test: R4-5.field-issues-name-their-path
@both
def test_each_missing_or_mistyped_field_is_named_by_its_path(target):
    with live_app(target, "external-systems") as app:
        got = app.ask(LIST + """
told = [list_company(body) for body in ({"id": "m-1", "email": "f@example.org"}, {}, {"id": "w-1", "name": 7, "email": "f@example.org"})]
return {"seen": [[t.status, t.error, t.code, t.issues] for t in told], "stored": len(events())}
""")

    def refused(*fields: str) -> list:
        return [400, "INVALID_INPUT", "INVALID_INPUT", [["data", field] for field in fields]]

    assert got == {"seen": [refused("name"), refused("id", "name", "email"), refused("name")], "stored": 0}


# blueprint-test: R4-6.correlation-header-order
@both
def test_the_correlation_id_comes_from_the_first_of_three_headers_or_is_a_new_ulid(target):
    with live_app(target, "external-systems") as app:
        got = app.ask(LIST + """
every = {"x-correlation-id": "a", "x-request-id": "b", "request-id": "c"}
two = {"x-request-id": "b", "request-id": "c"}
return [post("/listing/list-company", {}, headers).headers["x-correlation-id"] for headers in (every, two, {"request-id": "c"}, {})]
""")
    assert got[:3] == ["a", "b", "c"]
    assert re.fullmatch("[0-9A-HJKMNP-TV-Z]{26}", got[3]), got


# blueprint-test: R4-6.http-command-events-keep-the-correlation
@both
def test_the_event_of_a_command_has_the_correlation_id_of_the_request(target):
    with live_app(target, "external-systems") as app:
        got = app.ask(LIST + """
told = list_company({"id": "c1", **firm}, {"x-correlation-id": "corr-1"})
return [told.status, [e["correlation"] for e in events()]]
""")
    assert got == [200, ["corr-1"]]


# blueprint-test: R4-6.webhook-command-carries-the-request-correlation
@both
def test_the_event_of_a_webhook_call_has_the_correlation_id_of_the_request(target):
    with live_app(target, "external-systems", env={"PSP_WEBHOOK_SECRET": "it-secret"}) as app:
        got = app.ask("""
import hashlib
import hmac
boot()
started()
body = json.dumps({"paymentId": "p1", "amount": 5})
signature = hmac.new(b"it-secret", body.encode(), hashlib.sha256).hexdigest()
told = post("/hooks/psp/payment-settled", body, {"x-signature": signature, "x-correlation-id": "hook-1"})
return [told.status, [e["correlation"] for e in events()][-1:]]
""")
    assert got == [200, ["hook-1"]]


TRACED = """
boot()
started()
def company(slug, name="Firma"):
    return {"slug": slug, "name": name, "district": "ML", "branchCodes": [], "listedOn": "2026-01-01"}
"""


# blueprint-test: R3-8.minted-ids-are-uuidv7
@both
def test_minted_ids_are_uuidv7_and_sort_by_time(target):
    with live_app(target, "directory") as app:
        got = app.ask(TRACED + """
ids = []
for slug in "ab":
    ids.append(post("/listing/list-company", company(slug)).body["id"])
    wait(6)
return ids
""")
    assert all(UUID_V7.fullmatch(one) for one in got), got
    assert got[0] < got[1], got


SIX = TRACED + """
answers = [post("/listing/list-company", body).status for body in (company("a"), company("b"), company("c", 7), "not json")]
answers += [get("/listing/find-companies?" + query).status for query in ("page=two", "district=ML")]
"""
COMMAND, QUERY = "directory.company.list-company", "directory.listing.find-companies"


def store_of(target: str) -> str:
    return "eventsourcingdb" if target == ESDB else "postgresql"


# blueprint-test: R3-5.spans-are-the-contract
@both
def test_the_spans_are_those_of_the_contract(target):
    with live_app(target, "directory") as app:
        got = app.ask(SIX + 'return {"answers": answers, "spans": spans()}')
    store = store_of(target)
    assert got["answers"] == [200, 200, 400, 400, 400, 400]

    def named(name: str) -> list[dict]:
        return [span for span in got["spans"] if span["name"] == name]

    assert {span["name"] for span in got["spans"]} == {
        "HTTP GET /listing/find-companies", "HTTP POST /listing/list-company", f"{store}.writeEvents", "router.route"}
    posts = named("HTTP POST /listing/list-company")
    assert [(s["kind"], s["error"], s["attributes"]["http.status_code"]) for s in posts] == [
        ("SERVER", False, 200), ("SERVER", False, 200), ("SERVER", True, 400), ("SERVER", True, 400)]
    for span in posts:
        told = span["attributes"]
        assert (told["http.method"], told["url.path"]) == ("POST", "/listing/list-company")
        assert isinstance(told["http.target"], str) and isinstance(told["correlation_id"], str)
    routed = [(s["kind"], s["error"], s["attributes"]["messaging.router_name"], s["attributes"]["messaging.destination"],
               s["attributes"]["messaging.system"], s["attributes"]["messaging.operation"], type(s["attributes"]["correlation_id"]))
              for s in named("router.route")]
    assert routed == [
        *[("INTERNAL", error, "commandRouter", COMMAND, "nimbusRouter", "route", str) for error in (False, False, True)],
        *[("INTERNAL", True, "queryRouter", QUERY, "nimbusRouter", "route", str)] * 2]
    assert [(s["kind"], s["error"], s["attributes"]["db.system"], s["attributes"]["db.operation"])
            for s in named(f"{store}.writeEvents")] == [("CLIENT", False, store, "writeEvents")] * 2


# blueprint-test: R3-5.metrics-are-the-contract
@both
def test_the_metrics_are_those_of_the_contract(target):
    with live_app(target, "directory") as app:
        got = {metric["name"]: metric for metric in app.ask(SIX + "return measured()")}
    store = store_of(target)

    def routed(router: str, message: str, status: str, value: int) -> dict:
        return {"labels": {"router_name": router, "message_type": message, "status": status}, "value": value}

    assert set(got) == {f"{store}_event_size_bytes", f"{store}_operation_duration_seconds", f"{store}_operation_total",
                        "router_messages_routed_total", "router_routing_duration_seconds"}
    assert got["router_messages_routed_total"]["points"] == [
        routed("commandRouter", COMMAND, "error", 1), routed("commandRouter", COMMAND, "success", 2),
        routed("queryRouter", QUERY, "error", 2)]
    duration = got["router_routing_duration_seconds"]
    assert (duration["unit"], [sorted(p["labels"]) for p in duration["points"]]) == ("s", [["message_type", "router_name"]] * 2)
    assert got[f"{store}_operation_total"]["points"] == [{"labels": {"operation": "writeEvents", "status": "success"}, "value": 2}]
    writes = got[f"{store}_operation_duration_seconds"]
    assert (writes["unit"], [p["labels"] for p in writes["points"]]) == ("s", [{"operation": "writeEvents"}])
    size = got[f"{store}_event_size_bytes"]
    assert (size["unit"], size["points"]) == ("By", [{"labels": {}, "value": 2}])


# blueprint-test: R3-5.failed-append-is-an-error-span
@both
def test_an_append_that_fails_its_precondition_is_an_error_span_and_count(target):
    with live_app(target, "external-systems") as app:
        got = app.ask(LIST + """
first, second = list_company({"id": "d1", **firm}), list_company({"id": "d1", **firm})
return {"answers": [first.status, second.status, second.code], "spans": [s["error"] for s in spans(store_name + ".writeEvents")],
        "total": next(m["points"] for m in measured() if m["name"] == store_name + "_operation_total")}
""")
    assert got == {"answers": [200, 409, "SUBJECT_NOT_PRISTINE"], "spans": [False, True],
                   "total": [{"labels": {"operation": "writeEvents", "status": status}, "value": 1} for status in ("error", "success")]}


ROUTED = 'next((m["points"] for m in measured() if m["name"] == "router_messages_routed_total"), [])'


# blueprint-test: R3-6.refused-field-is-a-router-error
@both
def test_a_refused_field_is_an_error_of_the_router(target):
    with live_app(target, "directory") as app:
        got = app.ask(TRACED + f"""
told = post("/listing/list-company", company("a", 7))
return [told.status, told.body["error"], [s["error"] for s in spans("router.route")], {ROUTED}]
""")
    labels = {"router_name": "commandRouter", "message_type": COMMAND, "status": "error"}
    assert got == [400, "INVALID_INPUT", [True], [{"labels": labels, "value": 1}]]


# blueprint-test: R3-6.not-json-never-reaches-the-router
@both
def test_a_body_that_is_not_json_never_reaches_the_router(target):
    with live_app(target, "directory") as app:
        got = app.ask(TRACED + f"""
told = post("/listing/list-company", "not json")
return [told.status, told.body["details"]["errorCode"], [[s["name"], s["error"]] for s in spans()], {ROUTED}]
""")
    assert got == [400, "INVALID_BODY", [["HTTP POST /listing/list-company", True]], []]


# blueprint-test: P1002-5.appends-carry-their-precondition
@both
def test_an_append_on_an_old_version_or_a_taken_subject_stores_nothing(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
added = "library.copy.copy-added"
append(added, "/copy/c1", {"id": "c1", "titleId": "t1"})
version = store.load("/copy/c1").version
append("library.copy.copy-withdrawn", "/copy/c1", {"id": "c1"})
tries = [("/copy/c1", [store.is_subject_on_version("/copy/c1", version)]), ("/copy/c1", [store.is_subject_pristine("/copy/c1")]),
         ("/copy/c2", [store.is_subject_pristine("/copy/c2"), store.is_subject_populated("/copy/c2")])]
lost = [thrown(lambda: append(added, subject, {}, preconditions)) for subject, preconditions in tries]
return {"seen": [[isinstance(e, store.PreconditionFailed), e.which] for e in lost], "stored": len(events())}
""")
    assert got == {"seen": [[True, 0], [True, 0], [True, 1]], "stored": 2}


# blueprint-test: P1002-5.lost-race-decides-again
@both
def test_a_command_that_lost_its_race_is_decided_again(target):
    with live_app(target, "orders") as app:
        got = app.ask("""
boot()
started()
order = post("/orders/place-order", {"customerName": "c1", "total": 5}).body["id"]
paid = post("/orders/pay-order", {"id": order, "paidAmount": 5}).status
rivals = [1]
def before(*_):
    if rivals:
        rivals.pop()
        append("orders.order.order-shipped", f"/order/{order}", {"id": order})
on_store(append=before)
told = post("/orders/ship-order", {"id": order})
return [paid, told.status, told.body["details"]["errorCode"], told.body["message"], len(events("orders.order.order-shipped"))]
""")
    assert got == [200, 409, "ILLEGAL_TRANSITION", 'ship-order is not allowed while "shipped"', 1]


# blueprint-test: P1002-5.three-lost-races-answer-conflict
@both
def test_three_lost_races_are_answered_as_a_conflict(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
started()
append("library.copy.copy-added", "/copy/c1", {"id": "c1", "titleId": "t1"})
times, mine = [], [False]
def before(*_):
    if mine[0]:
        return
    mine[0] = True
    times.append(time.monotonic())
    append("library.copy.copy-shelved", "/copy/c1", {"id": "c1"})
    mine[0] = False
on_store(append=before)
told = post("/circulation/withdraw-copy", {"id": "c1", "reason": "worn"})
return {"status": told.status, "body": told.body, "pauses": [(b - a) * 1000 for a, b in zip(times, times[1:])],
        "withdrawn": len(events("library.copy.copy-withdrawn"))}
""")
    assert (got["status"], got["body"], got["withdrawn"]) == (409, {
        "error": "CONFLICT", "message": "withdraw-copy lost 3 concurrent writes",
        "details": {"errorCode": "CONCURRENCY_CONFLICT", "command": "withdraw-copy"}}, 0)
    assert len(got["pauses"]) == 2 and got["pauses"][0] >= 5 and got["pauses"][1] >= 10, got


# blueprint-test: S2-errors.unexpected-error-is-the-fixed-500
@both
def test_an_unexpected_error_is_the_fixed_500(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
started()
def broken(name, data):
    raise RuntimeError("secret-text")
on_command(broken)
told = post("/circulation/withdraw-copy", {"id": "c1", "reason": "worn"})
return {"status": told.status, "body": told.body, "critical": len(logged("critical", "secret-text"))}
""")
    assert got == {"status": 500, "critical": 1, "body": {
        "error": "INTERNAL_SERVER_ERROR", "message": "Internal server error", "details": {"errorCode": "INTERNAL_SERVER_ERROR"}}}


# blueprint-test: S3-write.event-that-breaks-its-schema-is-not-stored
@both
def test_an_event_that_breaks_its_schema_is_not_stored(target):
    with live_app(target, "directory") as app:
        got = app.ask("""
boot()
started()
data = {"slug": "a", "name": "Firma", "district": "ML", "branchCodes": ["CT-1", 7], "listedOn": "2026-01-01"}
# the path of a decided command: the check of the writer stands before the append
inside = thrown(lambda: store.append("/company/c1", [DomainEvent("directory.company.listed", {"id": "c1", **data})], []))
told = post("/listing/list-company", data)
return {"code": rule.error_code(inside), "text": str(inside), "status": told.status, "stored": len(events())}
""")
    assert (got["code"], got["status"], got["stored"]) == ("SCHEMA_MISMATCH", 400, 0), got
    assert "branchCodes[1]" in got["text"]
