"""Calls to and from external systems, on real stores and with a real HTTP receiver."""

from __future__ import annotations

import pytest
from live import both, live_app

EXTERNAL = "0010-external-systems"
NO_POSTBOX = [{"file": "external-systems/outbound/postbox.yaml", "from": None, "to": None}]

MAIL = """
ID = "handler_send_welcome_mail_1"
def torn(wire, code):
    # the bytes of the answer arrive before the reset
    lines = [f"HTTP/1.1 {code} X", "content-length: 40", "", '{"trunca']
    wire.conn.sendall((chr(13) + chr(10)).join(lines).encode())
    wait(50)
    wire.reset()
def receiver(answer):
    server = stand_in(answer)
    os.environ["POSTBOX_BASE_URL"] = server.url
    return server.asked
def ready():
    boot()
    started()
    follow(ID)
def list_company(one):
    return post("/listing/list-company", {"id": one, "name": "Firma", "email": one + "@example.org"}).status
"""


# blueprint-test: R4-4.cut-off-answer-retries-one-key-and-halts
@both
def test_a_2xx_whose_body_is_cut_off_is_tried_again_under_one_key_and_halts(target):
    with live_app(target, EXTERNAL) as app:
        got = app.ask(MAIL + """
cut = [True]
asked = receiver(lambda wire: torn(wire, 201) if cut[0] else wire.send(201, {}))
keys = lambda: [wire.headers["idempotency-key"] for wire in asked]
ready()
record_pauses()
list_company("a")
until_state("halted", ID, 30_000)
halted = status(ID)
first, event = keys(), halted["event"]["id"]
skipped = ops("skip", ID, event).code
cut[0] = False
until_state("running", ID)
list_company("b")
settled(ID)
second = events("storefront.company.listed")[-1]["id"]
return {"state": halted["state"], "attempts": halted["attempts"], "error": halted["error"], "tried": len(first),
        "first": set(first) == {f"{ID}:{event}:0"}, "skipped": skipped, "after": status(ID)["state"],
        "later": [key == f"{ID}:{second}:0" for key in keys()[len(first):]]}
""")
    assert got.pop("error").endswith("POST /smtp/email: broken-answer")
    assert got.pop("tried") >= 3
    assert got == {"state": "halted", "attempts": 3, "first": True, "skipped": 0, "after": "running", "later": [True]}


# blueprint-test: R4-4.cut-off-error-answer-counts
@both
def test_an_error_answer_that_is_cut_off_counts(target):
    with live_app(target, EXTERNAL) as app:
        got = app.ask(MAIL + """
asked = receiver(lambda wire: torn(wire, 500))
ready()
record_pauses()
list_company("a")
until_state("halted", ID, 30_000)
return {"state": status(ID)["state"], "attempts": status(ID)["attempts"], "asked": len(asked) >= 3}
""")
    assert got == {"state": "halted", "attempts": 3, "asked": True}


# blueprint-test: R4-4.no-answer-is-transient
@both
def test_a_receiver_that_refuses_the_connection_never_counts(target):
    with live_app(target, EXTERNAL) as app:
        got = app.ask(MAIL + """
closed = socket.create_server(("127.0.0.1", 0))
port = closed.getsockname()[1]
closed.close()
os.environ["POSTBOX_BASE_URL"] = f"http://127.0.0.1:{port}"
ready()
record_pauses()
list_company("a")
until_state("retrying", ID)
states = set()
for _ in range(50):  # more rounds than a failure that counts would have
    told = status(ID)
    states.add(f"{told['state']} {told['attempts']}")
    wait(100)
server = stand_in(lambda wire: wire.send(201, {}), port)
settled(ID)
until_state("running", ID)
return {"states": sorted(states), "delivered": len(server.asked), "state": status(ID)["state"]}
""")
    assert got == {"states": ["retrying 0"], "delivered": 1, "state": "running"}


# blueprint-test: P0010.slow-answer-ends-after-10-seconds
@both
def test_an_answer_that_trickles_in_ends_after_ten_seconds_and_fails(target):
    with live_app(target, EXTERNAL, events=False) as app:
        got = app.ask(MAIL + """
from shared import external
sent = []
def trickle(wire):
    wire.conn.sendall((chr(13) + chr(10)).join(["HTTP/1.1 201 Created", "content-length: 1000", "", ""]).encode())
    for _ in range(20):
        wait(1000)
        wire.conn.sendall(b"x")
        sent.append(1)
receiver(trickle)
start = time.monotonic()
error = thrown(lambda: external.send_transactional_template(event={"email": "a@x"}))
return {"seconds": time.monotonic() - start, "sent": len(sent) >= 8, "error": str(error), "transient": error.transient}
""")
    assert 9.9 <= got["seconds"] <= 12, got
    assert got["error"].endswith("POST /smtp/email: broken-answer")
    assert (got["sent"], got["transient"]) == (True, False)


# blueprint-test: P0010.answer-after-6-seconds-is-one-call
@both
def test_an_answer_after_six_seconds_is_one_call(target):
    with live_app(target, EXTERNAL) as app:
        got = app.ask(MAIL + """
asked = receiver(lambda wire: (wait(6000), wire.send(201, {})))
ready()
list_company("a")
settled(ID)
wait(1500)
return {"calls": len(asked), "state": status(ID)["state"]}
""")
    assert got == {"calls": 1, "state": "running"}


# blueprint-test: P0010.unwired-capability-fails-by-name
@both
def test_a_capability_without_a_call_fails_by_its_name(target):
    with live_app(target, EXTERNAL, edits=NO_POSTBOX, events=False) as app:
        got = app.ask("""
from shared import external
return str(thrown(lambda: external.send_transactional_template(event={"email": "a@x"})))
""")
    assert all(text in got for text in ("not wired", "postbox", "send-transactional-template")), got


# blueprint-test: R7-11.unwired-handler-halts
@both
def test_a_handler_whose_call_is_not_wired_halts_and_is_named_by_health(target):
    with live_app(target, EXTERNAL, edits=NO_POSTBOX) as app:
        got = app.ask(MAIL + """
ready()
record_pauses()
before = position(ID)
list_company("a")
until_state("halted", ID)
wait(300)
told, health = status(ID), get("/health")
return {"state": told["state"], "attempts": told["attempts"], "error": told["error"], "stays": position(ID) == before,
        "health": [health.status, health.body["status"]["subscriptions"], [s["id"] for s in health.body["haltedSubscriptions"]]]}
""")
    error = got.pop("error")
    assert "postbox" in error and "send-transactional-template" in error
    assert got == {"state": "halted", "attempts": 3, "stays": True, "health": [200, "HALTED", ["handler_send_welcome_mail_1"]]}


# blueprint-test: P1002-16.at-most-once-follows-the-rule
@both
@pytest.mark.parametrize("guarantee", ["at-most-once", "at-least-once"])
def test_a_handler_halts_at_the_third_failure_whatever_it_declares(target, guarantee):
    edits = [{"file": "model/storefront.esdm.yaml", "from": "deliveryGuarantee: at-most-once", "to": f"deliveryGuarantee: {guarantee}"}]
    with live_app(target, EXTERNAL, edits=[] if guarantee == "at-most-once" else edits) as app:
        got = app.ask(MAIL + """
asked = receiver(lambda wire: wire.send(500, "broken"))
ready()
record_pauses()
list_company("a")
until_state("halted", ID)
return {"state": status(ID)["state"], "attempts": status(ID)["attempts"], "calls": len(asked)}
""")
    assert got == {"state": "halted", "attempts": 3, "calls": 6}


MUTATE = [{"file": "model/storefront.esdm.yaml",
           "from": "its stream.\nmetadata:\n  annotations:\n    esdm-extensions.io/lifecycle: create",
           "to": "its stream.\nmetadata:\n  annotations:\n    esdm-extensions.io/lifecycle: mutate"}]


# blueprint-test: R7-11.inbound-mutate-answers-the-id
@both
def test_an_inbound_route_onto_a_mutate_answers_the_id(target):
    with live_app(target, EXTERNAL, edits=MUTATE, env={"PSP_WEBHOOK_SECRET": "it-secret"}) as app:
        got = app.ask("""
import hashlib
import hmac
boot()
started()
append("storefront.payment.settled", "/payment/p1", {"id": "p1", "amount": 1})
body = json.dumps({"paymentId": "p1", "amount": 5})
answer = post("/hooks/psp/payment-settled", body, {"x-signature": hmac.new(b"it-secret", body.encode(), hashlib.sha256).hexdigest()})
return {"status": answer.status, "body": answer.body, "stored": [[e["subject"], e["data"]["amount"]] for e in events("storefront.payment.settled")]}
""")
    assert got == {"status": 200, "body": {"id": "p1"}, "stored": [["/payment/p1", 1], ["/payment/p1", 5]]}


# blueprint-test: P1003.external-systems-have-one-shape
@both
def test_the_catalog_says_what_each_capability_of_an_external_system_is_wired_to(target):
    with live_app(target, "external-systems", events=False, env={"DEV_CONSOLE": "true"}) as app:
        got = app.ask("""
boot()
started()
return get("/_dev/catalog").body["externalSystems"]
""")
    path = "/hooks/psp/payment-settled"
    assert got == [
        {"name": "psp", "direction": "bidirectional", "category": "payment",
         "capabilities": [{"name": "create-charge", "wired": "call", "method": "POST", "path": "/charges"},
                          {"name": "receive-payment-settled", "wired": "route", "method": "POST", "path": path}],
         "routes": [{"capability": "receive-payment-settled", "path": path, "command": "settle-payment"}]},
        {"name": "postbox", "direction": "outbound", "category": "mail",
         "capabilities": [{"name": "send-transactional-template", "wired": "call", "method": "POST", "path": "/smtp/email"}],
         "routes": []}]


# blueprint-test: R11-7.overloaded-receiver-is-transient
@both
def test_an_overloaded_receiver_never_counts(target):
    with live_app(target, EXTERNAL) as app:
        got = app.ask(MAIL + """
codes = [429, 502, 503, 504]
def answer(wire):
    number = len(server.asked) - 1
    if number >= 12:
        wire.send(201, {})
    elif number == 5:
        torn(wire, 502)
    else:
        wire.send(codes[number % 4], {})
server = stand_in(answer)
os.environ["POSTBOX_BASE_URL"] = server.url
ready()
record_pauses()
list_company("a")
states = set()
while position(ID) != store.head():
    told = status(ID)
    states.add(f"{told['state']} {told['attempts']}")
    wait(20)
until_state("running", ID)
return {"states": sorted(states - {"running 0"}), "asked": len(server.asked), "keys": len({w.headers["idempotency-key"] for w in server.asked}),
        "state": status(ID)["state"]}
""")
    assert got == {"states": ["retrying 0"], "asked": 13, "keys": 1, "state": "running"}


CALL = """
from shared import external
def call(url, path="/x", **over):
    os.environ["SHOP_BASE_URL"] = url
    return external.Call("shop", "call", "POST", path, "SHOP_BASE_URL", **over)
def failure(one, params=None):
    error = thrown(lambda: external.send(one, params or {}, {}))
    return None if error is None else [str(error), error.transient]
"""


# blueprint-test: R11-7.counting-answer-makes-the-call-count
@both
def test_one_answer_that_counts_makes_the_call_count(target):
    with live_app(target, EXTERNAL, events=False) as app:
        got = app.ask(CALL + """
seen = []
for codes in ([500, 503, 503], [503, 503, 301]):
    left = list(codes)
    server = stand_in(lambda wire: wire.send(left.pop(0), {}))
    seen.append([*failure(call(server.url, times=3))[1:], len(server.asked)])
return seen
""")
    assert got == [[False, 3], [False, 3]]


# blueprint-test: R11-24.call-without-its-key-is-not-sent
@both
def test_a_call_without_its_key_or_its_address_is_not_sent(target):
    with live_app(target, EXTERNAL) as app:
        got = app.ask(MAIL + """
from shared import external
asked = receiver(lambda wire: wire.send(201, {}))
tell = lambda effect: str(thrown(lambda: effect(event={"email": "a@x"}, command={"amount": 1, "currency": "EUR"})))
os.environ.pop("POSTBOX_API_KEY")
said = [tell(external.send_transactional_template)]
os.environ["POSTBOX_API_KEY"] = ""
said.append(tell(external.send_transactional_template))
os.environ.pop("PSP_BASE_URL")
said.append(tell(external.create_charge))
ready()
record_pauses()
list_company("a")
until_state("halted", ID, 30_000)
halted = status(ID)
before = len(asked)
os.environ["POSTBOX_API_KEY"] = "key"
code = ops("retry", ID).code
until_state("running", ID)
settled(ID)
return {"said": said, "attempts": halted["attempts"], "error": halted["error"], "before": before, "code": code, "after": len(asked)}
""")
    unset = "postbox.send-transactional-template POST /smtp/email: POSTBOX_API_KEY is not set"
    assert got.pop("error").endswith(unset)
    assert got == {"said": [unset, unset, "psp.create-charge POST /charges: PSP_BASE_URL is not set"], "attempts": 3, "before": 0, "code": 0,
                   "after": 1}


POSTBOX = "external-systems/outbound/postbox.yaml"
HOLE = [{"file": POSTBOX, "from": "path: /smtp/email", "to": "path: /smtp/{list}/mails"},
        {"file": POSTBOX, "from": "    body:\n", "to": "    params:\n      list: { type: string, from: event.name }\n    body:\n"}]
REACHABLE = [{"file": "model/storefront.esdm.yaml", "from": "sideEffects:\n",
              "to": "metadata: { annotations: { esdm-extensions.io/lang: feel } }\n"
                    "constraints: [{ name: reachable, rule: email != \"\" }]\nsideEffects:\n"}]
# every line the process prints beside its log
PRINTED = """
import builtins
lines, _print = [], builtins.print
builtins.print = lambda *parts, **named: lines.append(" ".join(map(str, parts)))
def everything():
    return chr(10).join([*lines, *(f"{line['message']} {line['error']}" for line in logs)])
def listed(one, **over):
    return post("/listing/list-company", {"id": one, "name": "Firma", "email": one + "@example.org", **over}).status
"""


# blueprint-test: R9-4.handler-constraint-stops-the-call
@both
def test_an_event_handler_makes_no_call_for_an_event_its_constraint_does_not_hold_for(target):
    with live_app(target, EXTERNAL, edits=REACHABLE) as app:
        got = app.ask(MAIL + PRINTED + """
asked = receiver(lambda wire: wire.send(201, {}))
ready()
listed("a", email="")
listed("b")
settled(ID)
return {"to": [wire.body["to"] for wire in asked], "lines": sum("reachable" in line for line in lines), "state": status(ID)["state"]}
""")
    assert got == {"to": ["b@example.org"], "lines": 1, "state": "running"}


# blueprint-test: R9-9.path-value-is-one-segment
@both
def test_a_value_in_the_path_of_a_call_is_one_encoded_segment(target):
    with live_app(target, EXTERNAL, edits=HOLE) as app:
        got = app.ask(MAIL + PRINTED + """
asked = receiver(lambda wire: wire.send(201, {}))
ready()
listed("a", name="a/b?c=1#d ü%")
settled(ID)
return [wire.path for wire in asked]
""")
    assert got == ["/smtp/a%2Fb%3Fc%3D1%23d%20%C3%BC%25/mails"]


# blueprint-test: R9-9.path-value-that-leaves-the-path-counts
@both
def test_a_value_that_would_leave_the_path_is_never_sent_and_counts(target):
    with live_app(target, EXTERNAL, edits=HOLE) as app:
        got = app.ask(MAIL + PRINTED + """
asked = receiver(lambda wire: wire.send(201, {}))
ready()
record_pauses()
seen = []
for n, name in enumerate(("", ".", "..")):
    listed(f"a{n}", name=name)
    until_state("halted", ID, 30_000)
    told = status(ID)
    seen.append([told["state"], told["attempts"], len(asked)])
    ops("skip", ID, told["event"]["id"])
    until_state("running", ID)
return seen
""")
    assert got == [["halted", 3, 0]] * 3


ANSWER = {"note": "x" * 5000, "mail": "a@example.org"}
MAIL_LOG = MAIL + PRINTED + """
import re
os.environ["POSTBOX_API_KEY"] = "top-secret"
receiver(lambda wire: wire.send(201, input))
ready()
listed("a")
settled(ID)
text = everything()
return {"status": "201" in text, "secret": "top-secret" in text, "mail": "a@example.org" in text, "answer": len((re.search("x{3,}", text) or [""])[0])}
"""


# blueprint-test: R9-20.answer-is-not-logged
@both
def test_the_log_of_a_call_has_its_status_and_nothing_of_the_bodies(target):
    with live_app(target, EXTERNAL) as app:
        assert app.ask(MAIL_LOG, ANSWER) == {"status": True, "secret": False, "mail": False, "answer": 0}


# blueprint-test: R9-20.logged-answer-is-cut
@both
def test_a_call_with_response_log_logs_the_first_2000_characters_of_the_answer(target):
    logs = [{"file": POSTBOX, "from": "    body:\n", "to": "    response: { log: true }\n    body:\n"}]
    with live_app(target, EXTERNAL, edits=logs) as app:
        got = app.ask(MAIL_LOG, ANSWER)
    # the receiver puts a blank behind each colon
    assert got == {"status": True, "secret": False, "mail": False, "answer": 2000 - len('{"note": "')}


HALTS = MAIL + PRINTED + CALL + """
os.environ["POSTBOX_API_KEY"] = "top-secret"
def halts():
    ready()
    record_pauses()
    listed("a", name="Secret Name")
    until_state("halted", ID, 60_000)
    told = status(ID)
    text = told["error"] + everything()
    return {"attempts": told["attempts"], "error": told["error"], "leaks": [t for t in ("Secret", "top-secret", "a@example.org") if t in text]}
"""


# blueprint-test: R10-5.redirect-is-not-followed
@both
def test_a_redirect_of_an_external_system_is_an_answer_that_counts(target):
    with live_app(target, EXTERNAL) as app:
        got = app.ask(HALTS + """
other = stand_in(lambda wire: wire.send(200, {}))
given = [0]
server = stand_in(lambda wire: wire.send(given[0], {}, location=other.url + "/caught"))
single = []
for given[0] in (301, 302, 303, 307, 308):
    single.append(failure(call(server.url)))
os.environ["POSTBOX_BASE_URL"] = server.url
return {"single": single, "halted": halts(), "caught": len(other.asked)}
""")
    halted = got["halted"]
    assert halted.pop("error").endswith("postbox.send-transactional-template POST /smtp/email: HTTP 308")
    assert got == {"single": [[f"shop.call POST /x: HTTP {code}", False] for code in (301, 302, 303, 307, 308)],
                   "halted": {"attempts": 3, "leaks": []}, "caught": 0}


# blueprint-test: R10-6.failed-call-names-one-word
@both
def test_the_error_of_a_failed_call_has_one_word_and_nothing_of_the_event(target):
    with live_app(target, EXTERNAL, edits=HOLE) as app:
        got = app.ask(HALTS + """
closed = socket.create_server(("127.0.0.1", 0))
port = closed.getsockname()[1]
closed.close()
plain = stand_in(lambda wire: wire.send(200, {}))
urls = {"refused": f"http://127.0.0.1:{port}", "dns": "http://no-such-host.invalid", "tls": plain.url.replace("http:", "https:"),
        "reset": stand_in(lambda wire: wire.reset()).url, "broken": stand_in(lambda wire: torn(wire, 201)).url,
        "failing": stand_in(lambda wire: wire.send(500, {})).url}
words = {name: failure(call(url, "/x/{id}"), {"id": "Secret"}) for name, url in urls.items()}
os.environ["POSTBOX_BASE_URL"] = urls["failing"]
return {"words": words, "halted": halts()}
""")
    words = {"refused": ("refused", True), "dns": ("dns", True), "tls": ("tls", True), "reset": ("reset", True), "broken": ("broken-answer", False),
             "failing": ("HTTP 500", False)}
    halted = got["halted"]
    assert halted.pop("error").endswith("postbox.send-transactional-template POST /smtp/{list}/mails: HTTP 500")
    assert got == {"words": {name: [f"shop.call POST /x/{{id}}: {word}", transient] for name, (word, transient) in words.items()},
                   "halted": {"attempts": 3, "leaks": []}}


PSP = {"PSP_WEBHOOK_SECRET": "it-secret"}
PAYMENT = "model/storefront.esdm.yaml"
HOOK = """
import hashlib
import hmac
PAID = "storefront.payment.settled"
def settle(**data):
    raw = json.dumps(data)
    return post("/hooks/psp/payment-settled", raw, {"x-signature": hmac.new(b"it-secret", raw.encode(), hashlib.sha256).hexdigest()})
boot()
started()
"""


# blueprint-test: R10-3.webhook-values-are-checked
@both
def test_the_values_of_a_webhook_are_checked(target):
    low = [{"file": PAYMENT, "from": "    amount: { type: integer }\n  required: [id, amount]\npublishes",
            "to": "    amount: { type: integer, minimum: 1 }\n  required: [id, amount]\npublishes"}]
    with live_app(target, EXTERNAL, edits=low, env=PSP) as app:
        got = app.ask(HOOK + """
low = settle(paymentId="p1", amount=0)
return {"low": [low.status, low.body["details"]["errorCode"]], "fits": settle(paymentId="p1", amount=1).status,
        "stored": [e["data"]["amount"] for e in events(PAID)]}
""")
    assert got == {"low": [400, "INVALID_INPUT"], "fits": 200, "stored": [1]}


# blueprint-test: R10-8.webhook-repeat-is-known-to-the-event-store
@both
@pytest.mark.parametrize("lifecycle", ["create", "mutate"])
def test_a_webhook_that_comes_twice_writes_once(target, lifecycle):
    edits = [] if lifecycle == "create" else [{
        "file": PAYMENT, "from": "its stream.\nmetadata:\n  annotations:\n    esdm-extensions.io/lifecycle: create",
        "to": "its stream.\nmetadata:\n  annotations:\n    esdm-extensions.io/lifecycle: mutate"}]
    with live_app(target, EXTERNAL, edits=edits, env=PSP) as app:
        got = app.ask(HOOK + """
if input == "mutate":
    append(PAID, "/payment/p1", {"id": "p1", "amount": 1, "status": "settled"})
before = len(events(PAID))
answers = together(*[lambda: settle(paymentId="p1", amount=5)] * 8)
at_once = len(events(PAID)) - before
notes = [name for name in get_db().list_collection_names() if "inbound" in name]
for name in notes:
    coll(name).delete_many({})
late = settle(paymentId="p1", amount=5)
return {"codes": sorted({a.status for a in [*answers, late]}), "at once": at_once, "late": len(events(PAID)) - before}
""", lifecycle)
    assert got == {"codes": [200], "at once": 1, "late": 1}
