"""What an operator and a caller see of a running app: limits, stops, large rows, health and answers without secrets."""

from __future__ import annotations

import http.client
import json
import os
import re
import signal
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg
import pytest
from live import both, free_port, live_app, on_esdb, on_postgres, opened

EXTERNAL, SEARCH = "0010-external-systems", "0009-search-index"
FULL = os.environ.get("ESDM_TEST_TIER") == "full"
full = pytest.mark.skipif(not FULL, reason="full tier")
MIB = 1024 * 1024
UNAVAILABLE = {"error": "SERVICE_UNAVAILABLE", "message": "A store gave no answer in time", "details": {"errorCode": "STORE_UNAVAILABLE"}}


def until(ask, seconds: float = 20) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if ask():
            return True
        time.sleep(0.02)
    return False


def refused(message: str, code: str = "INVALID_BODY") -> dict:
    return {"error": "INVALID_INPUT", "message": message, "details": {"errorCode": code}}


def asked(port: int, method: str, path: str, body=None, chunked: bool = False, seconds: float = 60) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=seconds)
    try:
        conn.request(method, path, body, {"content-type": "application/json"}, encode_chunked=chunked)
        answer = conn.getresponse()
        return answer.status, json.loads(answer.read())
    finally:
        conn.close()


def serving(app, **env: str):
    """The api behind its web server, once it answers."""
    port = free_port()
    api = opened(app, port, APP_ROLE="api", **env)

    def ready() -> bool:
        try:
            return asked(port, "GET", "/health/ready")[0] == 200
        except (OSError, http.client.HTTPException):
            return False

    assert until(ready, 60), api.output()
    return api, port


# blueprint-test: R11-20.body-above-the-limit-is-413
@both
def test_a_body_of_one_mib_is_taken_and_one_byte_more_is_not(target):
    def filled(one: str, size: int) -> bytes:
        return json.dumps({"id": one, "name": "Firma", "email": "a@example.org"}).encode().ljust(size)

    def parts(raw: bytes):
        return (raw[at:at + 65_536] for at in range(0, len(raw), 65_536))

    too_large = (413, {"error": "BODY_TOO_LARGE", "message": "The request body has more than 1048576 bytes",
                       "details": {"errorCode": "BODY_TOO_LARGE"}})
    path = "/listing/list-company"
    with live_app(target, EXTERNAL) as app:
        app.ask("boot()\nstarted()")
        _, port = serving(app)
        assert asked(port, "POST", path, filled("a", MIB))[0] == 200
        assert asked(port, "POST", path, parts(filled("b", MIB)), chunked=True)[0] == 200
        assert asked(port, "POST", path, filled("c", MIB + 1)) == too_large
        assert asked(port, "POST", path, parts(filled("d", MIB + 1)), chunked=True) == too_large
        assert asked(port, "POST", path, filled("e", 17 * MIB)) == too_large
        assert asked(port, "POST", "/hooks/psp/payment-settled", filled("f", MIB + 1)) == too_large
        assert asked(port, "GET", "/health")[1]["status"]["httpApi"] == "OK"
        assert app.ask('return sorted(e["data"]["id"] for e in events())') == ["a", "b"]


# blueprint-test: R11-36.body-that-is-no-utf-8-is-400
@both
def test_a_body_that_is_no_utf_8_is_refused(target):
    with live_app(target, EXTERNAL) as app:
        got = app.ask("""
boot()
started()
def send(name):
    answer = post("/listing/list-company", b'{"id":"a","name":"' + name + b'","email":"a@example.org"}')
    return [answer.status, answer.body]
bad = [send(name) for name in (b"\\xff", b"\\xc3", b"\\xc0\\xaf", b"\\xed\\xa0\\x80", b"\\xf4\\x90\\x80\\x80")]
return {"bad": bad, "good": send(b"\\xc3\\xa4")[0], "names": [e["data"]["name"] for e in events()]}
""")
    assert got == {"bad": [[400, refused("The request body is not valid JSON")]] * 5, "good": 200, "names": ["ä"]}


def slow_append(files: dict[str, str]) -> None:
    files["shared/store.py"] += """

_append_now = append


def append(*args, **named):
    import time
    stored = _append_now(*args, **named)
    time.sleep(0.5)
    return stored
"""


# blueprint-test: R11-22.stored-commands-are-answered-on-a-stop
@both
def test_a_stop_answers_the_commands_that_are_stored(target):
    with live_app(target, EXTERNAL, change=slow_append) as app:
        app.ask("boot()\nstarted()")
        api, port = serving(app, WEB_CONCURRENCY="2")
        answered, ended = set(), threading.Event()

        def client(c: int) -> None:
            conn, n = None, 0
            while not ended.is_set():
                one, n = f"c{c}-{n}", n + 1
                try:
                    conn = conn or http.client.HTTPConnection("127.0.0.1", port, timeout=30)
                    conn.request("POST", "/listing/list-company", json.dumps({"id": one, "name": "Firma", "email": "a@example.org"}))
                    answer = conn.getresponse()
                    answer.read()
                    if answer.status == 200:
                        answered.add(one)
                except (OSError, http.client.HTTPException):
                    conn = None
                    time.sleep(0.01)

        clients = [threading.Thread(target=client, args=(c,)) for c in range(40)]
        for one in clients:
            one.start()
        try:
            assert until(lambda: len(answered) > 60, 60), api.output()
            api.child.send_signal(signal.SIGTERM)
            code = api.exit(30)
        finally:
            ended.set()
            for one in clients:
                one.join()
        stored = app.ask('return [e["data"]["id"] for e in events()]')
        assert (code, [one for one in stored if one not in answered]) == (0, []), api.output()


# blueprint-test: R11-22.stop-ends-at-its-deadline
@both
def test_a_request_that_never_ends_does_not_hold_up_the_stop(target):
    with live_app(target, EXTERNAL) as app:
        app.ask("boot()\nstarted()")
        api, port = serving(app, WEB_CONCURRENCY="2")
        with socket.create_connection(("127.0.0.1", port)) as slow:
            slow.sendall(b"POST /listing/list-company HTTP/1.1\r\nhost: x\r\ncontent-length: 50\r\n\r\n{")
            time.sleep(0.3)
            start = time.monotonic()
            api.child.send_signal(signal.SIGTERM)
            code = api.exit(30)
            took = time.monotonic() - start
        assert code == 0 and 7.5 < took < 15, (code, took)


LARGE_ROWS = """
boot()
started()
size = 4 * 1024 * 1024
for n in range(input):
    coll("rm_companies").insert_one({"_id": f"c{n:03}", "id": f"c{n:03}", "name": "Firma", "city": "Probehausen", "description": "x" * size, "lat": 51, "lng": 7, "_position": n})
def short(query):
    answer = get("/listing/find-companies?pageSize=" + query)
    if answer.status != 200:
        return [answer.status, answer.body]
    items = answer.body["items"]
    return [answer.status, answer.body["total"], [int(i["id"][1:]) for i in items], all(len(i["description"]) == size and "_position" not in i for i in items)]
return [short("50"), short("50&near=51,7&sort=distance"), short("2&page=2")]
"""


# blueprint-test: R11-25.page-of-large-rows-answers
@both
@pytest.mark.parametrize("rows", [5, pytest.param(28, marks=full)])
def test_a_page_of_large_rows_answers(target, rows):
    with live_app(target, SEARCH, events=False) as app:
        whole, near, second = app.ask(LARGE_ROWS, rows)
    assert (whole, second) == ([200, rows, list(range(rows)), True], [200, rows, [2, 3], True])
    assert near[:2] == [200, rows]


# blueprint-test: R11-26.vocabulary-above-16-mb-starts
@both
def test_an_app_whose_search_words_fill_more_than_one_document_starts(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask("""
boot()
rows, letters = coll("rm_companies"), str.maketrans("0123456789", "bcdfghjklm")
for r in range(200):
    words = [f"{r * 100 + w:06}".translate(letters) + "x" * 994 for w in range(100)]
    rows.insert_one({"_id": f"c{r}", "id": f"c{r}", "name": "Firma", "description": " ".join(words), "_position": r,
                     "_words": {"description": words}, "_second": {}, "_sort": {}})
coll("derived_fields").delete_many({})
words, counts = coll("rm_companies_vocabulary"), []
for run in (1, 2):
    if run == 2:
        words.delete_many({"_id": {"$type": "string"}})
    readiness.upgrade_rows()
    counts.append(words.count_documents({"_id": {"$type": "string"}}) >= 20_000)
return counts
""")
    assert got == [True, True]


# blueprint-test: R11-27.third-failure-at-boot-ends-the-process
@both
def test_a_boot_step_that_the_store_refuses_ends_the_process_at_the_third_try(target):
    with live_app(target, SEARCH, events=False) as app:
        app.ask('get_db().create_collection("derived_fields", validator={"never": 1})')
        worker = app.manage("worker", APP_ROLE="worker")
        assert worker.exit(120) == 1, worker.output()
        assert worker.output().count("waiting for readStore rows") == 2, worker.output()
        assert "boot failed: readStore rows: " in worker.output()
        assert "Document failed validation" in worker.output()


# blueprint-test: R11-28.silent-worker-is-degraded
@both
def test_health_names_a_worker_that_was_not_heard_of_for_a_minute(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask("""
import datetime as dt
boot()
started()
beats = coll("heartbeats")
def shown(age):
    at = None
    if age is not None:
        at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(seconds=age)
        beats.update_one({"_id": "worker"}, {"$set": {"at": at}}, upsert=True)
    answer = get("/health")
    return [answer.status, answer.body["status"]["worker"], answer.body["status"]["subscriptions"],
            [{**d, "since": dt.datetime.fromisoformat(d["since"]) == at} for d in answer.body["degraded"]]]
out = [shown(None), shown(50), shown(70)]
told = ops("status")
return {"out": out, "ops": [told.code, told.answer["status"]["worker"], [d["id"] for d in told.answer["degraded"]]]}
""")
    assert got == {"out": [[200, "OK", "OK", []], [200, "OK", "OK", []],
                           [200, "DEGRADED", "OK", [{"id": "worker", "since": True, "error": "no heartbeat for 60 s"}]]],
                   "ops": [1, "DEGRADED", ["worker"]]}


# blueprint-test: R11-28.worker-beats-in-the-read-store
@both
def test_the_worker_writes_its_heartbeat_every_ten_seconds(target):
    with live_app(target, SEARCH) as app:
        app.manage("worker", APP_ROLE="worker")
        gap = app.ask("""
at = lambda: (coll("heartbeats").find_one({"_id": "worker"}) or {}).get("at")
# the first one is of the boot
boot = until(at, 60_000)
until(lambda: at() != boot, 40_000)
first = at()
until(lambda: at() != first, 40_000)
return (at() - first).total_seconds()
""")
    assert 8 < gap < 30, gap


# blueprint-test: R11-29.worker-that-stands-still-ends-itself
@full
@both
def test_a_worker_whose_loops_stand_still_ends_itself(target):
    def stands(files: dict[str, str]) -> None:
        files["shared/feed.py"] += """

_follow = run


async def run(subscription):
    asyncio.get_running_loop().call_later(3, _stand)
    return await _follow(subscription)


def _stand():
    print("it stands", flush=True)
    while True:
        pass
"""

    with live_app(target, SEARCH, change=stands) as app:
        worker = app.manage("worker", APP_ROLE="worker", WORKER_PROCESSES="2")
        assert until(lambda: "it stands" in worker.output(), 60), worker.output()
        start = time.monotonic()
        code = worker.exit(120)
        took = time.monotonic() - start
        assert code != 0 and 25 < took < 90, (code, took)
        assert "stands still for 30 s" in worker.output()


# blueprint-test: R11-30.part-that-cannot-serve-ends-the-process
@both
@pytest.mark.parametrize("processes", ["1", "2"])
def test_an_api_that_cannot_listen_ends_with_1(target, processes):
    with live_app(target, SEARCH, events=False) as app, socket.create_server(("127.0.0.1", 0)) as taken:
        app.ask("boot()\nstarted()")
        api = opened(app, taken.getsockname()[1], APP_ROLE="api", WEB_CONCURRENCY=processes)
        assert api.exit(120) == 1, api.output()


# blueprint-test: R11-31.lost-read-store-answers-503-in-5-s
# blueprint-test: R11-33.answers-name-no-host
@both
def test_without_its_read_store_a_query_answers_after_5_s_and_says_nothing_of_the_store(target):
    with live_app(target, SEARCH) as app:
        got = app.ask("""
from urllib.parse import urlsplit
from proxy import Proxy
url = urlsplit(os.environ["MONGO_URL"])
proxy = Proxy(url.hostname, url.port)
os.environ["MONGO_URL"] = url._replace(netloc=f"127.0.0.1:{proxy.port}").geturl()
boot()
started()
before = get("/listing/find-companies").status
proxy.sever()
def timed(path):
    start = time.monotonic()
    answer = get(path)
    return [answer.status, answer.body, time.monotonic() - start]
timed("/listing/find-companies")
query, subscriptions, health = timed("/listing/find-companies"), timed("/health/subscriptions"), get("/health")
return {"before": before, "query": query, "subscriptions": subscriptions[:2],
        "health": [health.status, health.body["status"]["readStore"], health.body["status"]["worker"]],
        "logged": any(f"127.0.0.1:{proxy.port}" in line["message"] + line["error"] for line in logs if line["level"] in ("warning", "error"))}
""")
    *query, took = got.pop("query")
    assert query == [503, UNAVAILABLE] and 4 < took < 20, (query, took)
    assert got == {"before": 200, "subscriptions": [503, UNAVAILABLE], "health": [200, "ERROR", "ERROR"], "logged": True}


# blueprint-test: R11-32.span-has-no-query
@both
def test_the_span_of_a_request_has_the_path_without_the_query(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask("""
boot()
started()
get("/listing/find-companies?q=geheim&city=Probehausen")
get("/nothing?card=4711")
return [[s["attributes"].get("http.target"), s["attributes"].get("url.path"), [t for t in ("geheim", "4711", "Probehausen") if t in str(s)]]
        for s in spans() if s["kind"] == "SERVER"]
""")
    assert got == [[path, path, []] for path in ("/listing/find-companies", "/nothing")]


# blueprint-test: R11-34.id-has-a-maximum
@both
def test_an_id_of_a_create_from_outside_has_200_characters_at_most(target):
    with live_app(target, EXTERNAL) as app:
        got = app.ask("""
boot()
started()
def listed(one):
    answer = post("/listing/list-company", {"id": one, "name": "Firma", "email": "a@example.org"})
    return [answer.status, answer.body]
out = {"most": listed("b" * 200)[0], "long": listed("a" * 201), "both": listed("/" * 201)}
# a reaction passes on an id from before the limit
service().run_list_company({"id": "c" * 300, "name": "Firma", "email": "a@example.org"})
return {**out, "stored": [len(e["data"]["id"]) for e in events()]}
""")
    assert got == {"most": 200, "long": [400, refused("The id may have at most 200 characters", "INVALID_ID")],
                   "both": [400, refused("The id may only hold ASCII letters, digits, underscore and hyphen", "INVALID_ID")],
                   "stored": [200, 300]}


# blueprint-test: R11-34.longer-id-of-before-still-works
@both
def test_an_aggregate_with_a_longer_id_can_still_be_changed(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
started()
one = "o" * 300
append("library.fine.fine-charged", "/fine/" + one, {"id": one, "loanId": "l1", "readerId": "r1", "amount": 200, "status": "open"})
answer = post("/fines/pay-fine", {"id": one, "paidOn": "2026-01-01"})
return [answer.status, [[e["type"], len(e["subject"])] for e in events()]]
""")
    assert got == [200, [["library.fine.fine-charged", 306], ["library.fine.fine-paid", 306]]]


# blueprint-test: R11-37.correlation-header-counts-when-it-is-plain
@both
def test_a_correlation_header_counts_with_1_to_200_visible_ascii_characters(target):
    with live_app(target, EXTERNAL) as app:
        got = app.ask("""
import re
boot()
started()
def sent(one, **headers):
    answer = post("/listing/list-company", {"id": one, "name": "Firma", "email": "a@example.org"}, {k.replace("_", "-"): v for k, v in headers.items()})
    given = answer.headers.get("x-correlation-id")
    stored = next(e for e in events() if e["data"]["id"] == one)["correlation"]
    return "differs" if given != stored else "minted" if re.fullmatch("[0-9A-HJKMNP-TV-Z]{26}", given) else given
return [sent("a", x_correlation_id="c" * 200), sent("b", x_correlation_id="c" * 201), sent("c", x_correlation_id="", x_request_id="second"),
        sent("d", x_correlation_id="two words", request_id="third"), sent("e", x_correlation_id="caf\\u00e9"), sent("f")]
""")
    assert got == ["c" * 200, "minted", "second", "third", "minted", "minted"]


# blueprint-test: R11-11.wait-in-the-queue-counts
@full
@on_postgres
def test_the_wait_in_the_queue_counts_for_the_deadline_of_an_append(target):
    with live_app(target, "todo") as app:
        app.ask("boot()\nstarted()")
        # A free thread for each request: one that waits in the web server has not handed over its append yet.
        _, port = serving(app, WEB_CONCURRENCY="1", GUNICORN_THREADS="9")

        def add(title: str) -> tuple:
            status, body = asked(port, "POST", "/tasks/add-task", json.dumps({"title": title}))
            return status, body.get("details", {}).get("errorCode")

        with psycopg.connect(host=app.env["DB_HOST"], port=app.env["DB_PORT"], dbname=app.env["DB_NAME"], user=app.env["DB_USER"],
                             password=app.env["DB_PASSWORD"], autocommit=True) as sql, ThreadPoolExecutor(9) as pool:
            sql.execute("SELECT pg_advisory_lock(4711)")
            start = time.monotonic()
            sent = [pool.submit(add, "running")]
            time.sleep(1)
            sent += [pool.submit(add, f"waiting {n}") for n in range(8)]
            answers = [one.result() for one in sent]
            took = time.monotonic() - start
            sql.execute("SELECT pg_advisory_unlock(4711)")
        assert answers == [(503, "STORE_UNAVAILABLE")] * 9
        assert add("later")[0] == 200
        assert took < 35, took


class Mail:
    """A mail provider that answers after a time and keeps the keys of its calls."""

    def __init__(self, seconds: float = 0) -> None:
        self.keys: list[str] = []
        provider = self

        class Answers(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length") or 0))
                provider.keys.append(self.headers.get("idempotency-key") or "")
                time.sleep(seconds)
                self.send_response(201)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Answers)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


# blueprint-test: R11-12.stopped-worker-sends-nothing-twice
@both
def test_a_worker_that_is_told_to_stop_finishes_its_calls_and_saves_its_cursor(target):
    mail = Mail(1.5)
    with live_app(target, EXTERNAL, env={"POSTBOX_BASE_URL": mail.url, "POSTBOX_API_KEY": "k"}) as app:
        app.ask("""
boot()
started()
for one in ("a", "b", "c"):
    post("/listing/list-company", {"id": one, "name": "Firma", "email": one + "@example.org"})
""")
        worker = app.manage("worker", APP_ROLE="worker")
        assert until(lambda: len(mail.keys) == 3, 60), worker.output()
        start = time.monotonic()
        worker.child.send_signal(signal.SIGTERM)
        code = worker.exit(30)
        took = time.monotonic() - start
        app.manage("worker", APP_ROLE="worker")
        time.sleep(6)
        assert (code, len(mail.keys)) == (0, 3), worker.output()
        assert took < 8, took


def slow_outbox(files: dict[str, str]) -> None:
    """A sent command stays in the outbox for two ticks, so that the other worker sends it as well."""
    engine, pull = files["shared/process_engine.py"], '            self.instances.update_one({"_id": instance},\n                                      {"$pull": {"outbox"'
    assert engine.count(pull) == 1
    held = '            print(f"sent <{entry[\'id\']}>", flush=True)\n            time.sleep(2 * TICK_MS / 1000)\n'
    files["shared/process_engine.py"] = engine.replace(pull, held + pull)


# blueprint-test: R11-14.two-workers-take-effect-once
@full
@both
def test_two_workers_on_one_store_do_everything_once_calls_aside(target):
    mail = Mail()
    with live_app(target, env={"MAILER_BASE_URL": mail.url, "MAILER_API_KEY": "k"}, change=slow_outbox) as app:
        app.ask("boot()\nstarted()")
        workers = [app.manage("worker", APP_ROLE="worker", OPS_HEARTBEAT=str(app.folder / name)) for name in ("one", "two")]
        got = app.ask("""
for i in range(40):
    append("library.loan.loan-opened", f"/loan/l{i}", {"id": f"l{i}", "copyId": f"c{i}", "readerId": "r1", "email": "r1@example.org", "title": "T",
           "status": "on-loan", "remindAt": "2020-01-01T00:00:00.000Z", "dueAt": "2020-01-02T00:00:00.000Z"})
count = lambda kind: len(events(kind))
until(lambda: count("library.fine.fine-charged") >= 40, 90_000)
settled("pm_loan_watch_1")
until(lambda: coll("pm_loan_watch").count_documents({"outbox.0": {"$exists": True}}) == 0)
wait(1500)
return {"reminded": count("library.loan.borrower-reminded"), "overdue": count("library.loan.loan-overdue"), "fines": count("library.fine.fine-charged"),
        "halted": coll("pm_loan_watch").count_documents({"halted": {"$ne": None}}) + coll("subscriptions").count_documents({"state": "halted"})}
""")
        assert got == {"reminded": 40, "overdue": 40, "fines": 40, "halted": 0}
        one, two = (set(re.findall(r"sent <(.+?)>", worker.output())) for worker in workers)
        assert len(one & two) >= 10, f"{len(one)} and {len(two)} commands, {len(one & two)} of them by both workers"
        assert len(set(mail.keys)) == 40 and len(mail.keys) <= 80, len(mail.keys)


# blueprint-test: R11-36.marked-or-encoded-body-is-400
@both
def test_a_marked_or_packed_body_is_refused(target):
    with live_app(target, EXTERNAL) as app:
        got = app.ask("""
import gzip
import hashlib
import hmac
os.environ["PSP_WEBHOOK_SECRET"] = "it-secret"
boot()
started()
plain = b'{"id":"a","name":"Firma","email":"a@example.org"}'
packed, bomb = gzip.compress(plain), gzip.compress(plain + b" " * (50 << 20))
GZIP = {"content-encoding": "gzip"}
def send(body, headers, path="/listing/list-company"):
    answer = post(path, body, headers)
    return [answer.status, answer.body.get("details", {}).get("errorCode")]
def hook(body, headers):
    return send(body, headers | {"x-signature": hmac.new(b"it-secret", body, hashlib.sha256).hexdigest()}, "/hooks/psp/payment-settled")
marked = b"\\xef\\xbb\\xbf" + plain
bad = [send(marked, {}), send(packed, GZIP), send(plain, GZIP), send(bomb, GZIP), hook(marked, {}), hook(packed, GZIP)]
return {"bad": bad, "good": send(plain, {"content-encoding": "identity"})[0], "stored": len(events())}
""")
    assert got == {"bad": [[400, "INVALID_BODY"]] * 6, "good": 200, "stored": 1}


# the same text in the command and in its event, where no rule looks at it
NOTE = [{"file": "model/courses.esdm.yaml", "from": f"    {last}\n  required: [{required}]",
         "to": f"    {last}\n    note: {{ type: string }}\n  required: [{required}]"}
        for last, required in (("price: { type: number, minimum: 0 }", "course, student, price"),
                               ("channel: { type: string }", "booking, course, student, price, channel"))]


# blueprint-test: R11-20.event-above-the-limit-of-the-store-is-413
@on_esdb
def test_an_event_above_the_limit_of_the_store_is_refused_as_too_large(target):
    too_large = [413, {"error": "BODY_TOO_LARGE", "message": "An event of this command is larger than the event store accepts",
                       "details": {"errorCode": "BODY_TOO_LARGE"}}]
    sent = """
boot()
started()
body = dict(input["body"])
for path, first in input["first"]:
    body["course"] = post(path, first).body["id"]
stored = len(events())
big, small = (post(input["path"], body | {input["field"]: text}) for text in ("x" * 100_000, "x"))
return [[big.status, big.body], small.status, len(events()) - stored]
"""
    with live_app(target, EXTERNAL) as app:
        assert app.ask(sent, {"first": [], "path": "/listing/list-company", "body": {"id": "a", "email": "a@example.org"},
                              "field": "name"}) == [too_large, 200, 1]
    with live_app(target, "courses", edits=NOTE) as app:
        assert app.ask(sent, {"first": [["/enrolment/open-course", {"title": "Yoga", "seats": 3}]], "path": "/enrolment/book-seat",
                              "body": {"course": None, "student": "s1", "price": 5}, "field": "note"}) == [too_large, 200, 1]
        assert app.ask(sent, {"first": [["/enrolment/open-course", {"title": "Pilates", "seats": 3}]], "path": "/enrolment/book-seat",
                              "body": {"course": None, "price": 5}, "field": "student"}) == [too_large, 200, 1]


# the query of a precondition is longer than the one that was judged, so the write can be the first to be refused for it
@on_esdb
def test_a_precondition_above_the_limit_of_the_store_is_refused_as_too_large(target):
    with live_app(target) as app:
        got = app.ask("""
from shared import errors
long = store.Precondition("isEventQlQueryTrue", {"query": 'FROM e IN events WHERE e.type == "' + "x" * 110_000 + '" PROJECT INTO COUNT() == 0'})
found = [thrown(lambda: append("test.row.a", "/row/1", {}, [long])), thrown(lambda: store.query('e.type == "' + "x" * 110_000 + '"'))]
return [[[e.status, e.reason, *errors.to_http(e)] for e in found], len(events())]
""")
    envelope = {"error": "BODY_TOO_LARGE", "message": "An event of this command is larger than the event store accepts",
                "details": {"errorCode": "BODY_TOO_LARGE"}}
    assert got == [[[200, "query-too-long", 413, envelope], [413, "", 413, envelope]], 0]


# blueprint-test: R11-28.worker-beats-during-the-upgrade
@both
def test_a_long_upgrade_is_no_dead_worker(target):
    def held(files: dict[str, str]) -> None:
        files["shared/readiness.py"] += """

_upgrade_now = upgrade_rows


def upgrade_rows():
    import os
    import time
    while not os.path.exists("released"):
        time.sleep(0.05)
    _upgrade_now()
"""

    with live_app(target, SEARCH, change=held) as app:
        app.ask("return None")
        worker = app.manage("worker", APP_ROLE="worker")
        beats = app.ask("""
at = lambda: (coll("heartbeats").find_one({"_id": "worker"}) or {}).get("at")
seen = []
def next_one():
    found = at()
    if found is not None and found not in seen:
        seen.append(found)
    return len(seen) >= 3
until(next_one, 90_000)
return [len(seen), coll("subscriptions").count_documents({"position": {"$ne": None}})]
""")
        alive = app.ops("status", "--alive")["code"]
        (app.folder / "released").touch()
        runs = app.ask("""
ids = [s.id for s in subscriptions()]
return bool(until(lambda: coll("subscriptions").count_documents({"_id": {"$in": ids}, "state": "running"}) == len(ids), 60_000))
""")
        assert (beats, alive, runs) == ([3, 0], 0, True), worker.output()


# blueprint-test: R11-27.outage-at-any-step-is-waited-out
@both
def test_an_outage_while_the_start_positions_are_stored_is_waited_out(target):
    def away(files: dict[str, str]) -> None:
        files["shared/cursor.py"] += """

_rows_now, _left = _rows, [3]


class _Away:
    def __init__(self, rows):
        self._at = rows

    def __getattr__(self, name):
        if name.startswith(("update", "insert", "bulk", "replace")) and _left[0] > 0:
            from pymongo.errors import AutoReconnect
            _left[0] -= 1
            raise AutoReconnect("planted")
        return getattr(self._at, name)


def _rows():
    return _Away(_rows_now())
"""

    with live_app(target, change=away) as app:
        worker = app.manage("worker", APP_ROLE="worker")
        runs = app.ask("""
ids = [s.id for s in subscriptions()]
return bool(until(lambda: coll("subscriptions").count_documents({"_id": {"$in": ids}, "state": "running"}) == len(ids), 60_000))
""")
        assert (runs, worker.child.poll(), "waiting for subscription cursors" in worker.output()) == (True, None, True), worker.output()


# blueprint-test: R11-23.empty-password-ends-the-app
@on_postgres
def test_an_empty_password_ends_both_roles(target):
    with live_app(target) as app, socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(0)
        app.ask("boot()")
        port = str(listener.getsockname()[1])
        for role, command in (("api", "boot"), ("worker", "worker")):
            ended = app.manage(command, APP_ROLE=role, DB_PASSWORD="", DB_HOST="127.0.0.1", DB_PORT=port)
            assert ended.exit(60) == 78, ended.output()
            assert "eventStore" in ended.output() and "DB_PASSWORD" in ended.output()
        with pytest.raises(BlockingIOError):
            listener.accept()


# blueprint-test: R11-5.blocked-table-stays-within-the-bound
@on_postgres
def test_a_blocked_table_costs_a_bounded_number_of_connections(target):
    with live_app(target, "todo") as app:
        app.ask("boot()\nstarted()")
        api, port = serving(app, WEB_CONCURRENCY="2")
        env = app.env
        info = psycopg.conninfo.make_conninfo(host=env["DB_HOST"], port=env["DB_PORT"], dbname=env["DB_NAME"], user=env["DB_USER"],
                                              password=env["DB_PASSWORD"], application_name="the test")
        told: list[tuple[int, str | None, float]] = []
        ended = threading.Event()

        def caller(number: int) -> None:
            n = 0
            while not ended.is_set():
                n += 1
                body = {"title": f"{number}-{n}"} if number < 40 else {"id": f"none-{n}", "title": "x"}
                status, body = asked(port, "POST", "/tasks/add-task" if number < 40 else "/tasks/rename-task", json.dumps(body))
                told.append((status, body.get("details", {}).get("errorCode"), time.monotonic()))

        with psycopg.connect(info, autocommit=True) as sql, psycopg.connect(info) as held, ThreadPoolExecutor(60) as pool:
            def sessions(of: str = "TRUE") -> int:
                return sql.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                   f"AND application_name <> 'the test' AND {of}").fetchone()[0]

            held.execute("LOCK TABLE eventstore IN ACCESS EXCLUSIVE MODE")
            callers = [pool.submit(caller, n) for n in range(60)]
            seen, start, free = [], time.monotonic(), None
            while free is None or time.monotonic() < free + 5:
                seen.append(sessions())
                time.sleep(0.5)
                if free is None and time.monotonic() > start + 45:
                    held.rollback()
                    free = time.monotonic()
            ended.set()
            for one in callers:
                one.result()
            assert until(lambda: asked(port, "POST", "/tasks/add-task", json.dumps({"title": "after"}))[0] == 200, 55), api.output()
            time.sleep(30)
            assert max(seen) <= 11, seen
            assert {(status, code) for status, code, _ in told} <= {(200, None), (409, "ILLEGAL_TRANSITION"), (503, "STORE_UNAVAILABLE")}
            assert sessions() <= 10 and sessions("wait_event_type = 'Lock'") == 0
