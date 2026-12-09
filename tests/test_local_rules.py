"""What this generator decides for itself, beside the family contract: its own language, web server and worker."""

from __future__ import annotations

import json
import random
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor

import pytest
from family_app import ESDB, EXAMPLES, ask_app, family_app, model_app
from live import both, free_port, live_app, on_postgres
from models import CORE, SCOPE, STRING, aggregate, at, command, event, model_of, read_model

from esdm2python import queries, servers
from esdm2python.model import Schema, create_model, load_directory
from esdm2python.runtime import keyed, query
from esdm2python.runtime import subscriptions as rule


def test_an_implicit_context_says_nothing_about_an_error():
    try:
        try:
            raise ConnectionResetError("reset by peer")
        except ConnectionResetError:
            raise KeyError("rowKey")
    except KeyError as outer:
        assert rule.classify(outer) == rule.FATAL
        assert rule.describe(outer) == "KeyError: 'rowKey'"


def test_the_model_keeps_nested_and_element_types():
    schema = Schema.from_raw({"properties": {"tags": {"type": "array", "items": {"type": "string"}},
                                             "customer": {"type": "object", "properties": {"name": {"type": "string"}}}}})
    assert schema.field("tags").element.json_type == "string"
    assert schema.field("customer").property_named("name").json_type == "string"


def test_the_indexes_of_a_read_model_follow_the_constraints_of_its_queries():
    expected = {("directory", "companies"): ["district", "branchCodes", "slug"], ("library", "catalog"): ["status"],
                ("library", "fines"): ["readerId", "status"], ("library", "loans"): ["readerId", "copyId", "status"],
                ("library", "readers"): ["status", "cardNumber"], ("library", "titles"): ["genre", "authors", "isbn"]}
    for (example, name), fields in expected.items():
        model = create_model(load_directory(EXAMPLES[1] / example / "model"))
        context = next(c for c in model.bounded_contexts if c.read_model(name))
        assert queries.index_fields(context.queries, context.read_model(name)) == fields, (example, name)


def test_gunicorn_keeps_idle_connections_longer_than_the_pool_of_a_client():
    scope: dict = {}
    exec(compile(servers.GUNICORN_CONF, "gunicorn.conf.py", "exec"), scope)
    assert scope["keepalive"] > 90


@both
def test_every_process_registers_telemetry_and_the_image_has_the_sdk(target):
    files = family_app("library", target)
    assert "otel.register()" in files["config/wsgi.py"] and "otel.register()" in files["shared/management/commands/worker.py"]
    assert all(name in files["requirements.txt"] for name in ("opentelemetry-sdk", "opentelemetry-exporter-otlp-proto-http"))
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" in files[".env.example"]
    assert not any('"nimbus"' in text for path, text in files.items() if path.endswith(".py"))  # spans name this generator


# one process for everything wastes cores; a feed of a process manager belongs beside its engine, which its commits wake
@both
def test_the_worker_splits_every_subscription_once(target):
    got = ask_app(family_app("library", target), """
import os
from shared.management.commands import worker
every = sorted(s.id for s in worker.SUBSCRIPTIONS)
splits = []
for parts in (1, 2, 3, 4):
    split = [worker.part_of(part, parts) for part in range(parts)]
    splits.append([sorted(s.id for own, _ in split for s in own) == every, all(own for own, _ in split), [len(ticks) for _, ticks in split],
                   "pm_loan_watch_1" in [s.id for s in split[0][0]]])
os.environ.pop("WORKER_PROCESSES", None)
os.cpu_count = lambda: 16
default = worker.worker_processes()
os.environ["WORKER_PROCESSES"] = "1"
return {"splits": splits, "default": default > 1, "told": worker.worker_processes()}
""")
    assert got == {"splits": [[True, True, [1] + [0] * n, True] for n in range(4)], "default": True, "told": 1}


# asyncio.run with a new client per call cost 13.7 ms for each command of a process manager, 2.3 ms without
@pytest.mark.parametrize("target", [ESDB])
def test_calls_of_eventsourcingdb_reuse_the_connection_of_their_thread(target):
    with live_app(target) as app:
        got = app.ask("""
from proxy import Proxy
host, port = os.environ["ESDB_URL"].removeprefix("http://").split(":")
proxy = Proxy(host, int(port))
os.environ["ESDB_URL"] = f"http://127.0.0.1:{proxy.port}"
for n in range(20):
    append("test.row.a", f"/row/{n}")
    store.load(f"/row/{n}")
    lost = thrown(lambda: append("test.row.a", f"/row/{n}", {}, [store.is_subject_pristine(f"/row/{n}")]))
    broken = thrown(lambda: store.query("(("))
return [proxy.taken, lost.reason, broken.reason]
""".replace("from proxy", "import os\nfrom proxy"))
    assert got == [1, "precondition-violated", "query-malformed"]


# the store sends heartbeats while a write waits, so silence alone never ends a write that takes too long
# blueprint-test: R14-1.write-ends-in-time-with-heartbeats
@pytest.mark.parametrize("target", [ESDB])
def test_heartbeats_do_not_keep_a_write_open(target):
    with live_app(target, events=False) as app:
        got = app.ask("""
def answer(wire):
    wire.open()
    while True:
        wire.line({"type": "heartbeat", "data": {}})
        wait(1000)
os.environ["ESDB_URL"] = stand_in(answer).url
start = time.monotonic()
error = thrown(lambda: append("test.row.a", "/row/1"))
return [rule.classify(error), time.monotonic() - start]
""")
    assert got[0] == "transient"
    assert 9.9 <= got[1] <= 13


@both
def test_a_page_sorted_by_name_is_read_from_the_index_of_its_sort_copy(target):
    with live_app(target, "0009-search-index", events=False) as app:
        got = app.ask("""
from pymongo.collection import Collection
boot()
coll("rm_companies").insert_many([{"id": f"c{i}", "name": f"N{i}", "_sort_name": f"n{i:05}", "_sort_id": f"c{i}", "_position": 1} for i in range(2_000)])
asked = []
real = Collection.aggregate
Collection.aggregate = lambda self, pipeline, *a, **k: (asked.append(pipeline), real(self, pipeline, *a, **k))[1]
from listing.projections import COMPANIES
COMPANIES.reader().page([], [("name", False, "text")], 0, 15)
return asked[0]
""")
        explained = app.ask("""
told = get_db().command("explain", {"aggregate": "rm_companies", "pipeline": input[:1] + input[1]["$facet"]["rows"], "cursor": {}}, verbosity="queryPlanner")
return [name in json.dumps(told, default=str) for name in ("_sort_name_1_name_1_id_1", '"SORT"', "COLLSCAN")]
""", got)
    assert explained == [True, False, False]


# a projection of another context was left out without a word, and its rows stayed empty
@both
def test_a_read_model_takes_the_events_of_another_context(target):
    other = {"domain": "lab", "boundedContext": "desk"}
    model = model_of(aggregate("task", {"title": STRING}), event("task", "task-added", {"title": STRING}),
                     command("task", "add-task", "task-added", {"title": STRING}),
                     {"apiVersion": CORE, "kind": "bounded-context", "name": "desk", "scope": {"domain": "lab"}},
                     {**read_model("notes", {"id": STRING, "title": STRING}, [at("task", event="task-added", rule="Insert a row.")]), "scope": other})
    with live_app(target, model=model, events=False) as app:
        got = app.ask("""
boot()
from desk.projections import key_notes, project_notes
event = store_event("lab.task.task-added", "/task/t1", {"id": "t1", "title": "Anna"}, 1)
project_notes(event)
return [key_notes(event), [row["title"] for row in coll("rm_notes").find()]]
""")
    assert got == ["t1", ["Anna"]]


@both
def test_the_catalog_has_the_state_machine_and_the_hints_of_the_guards(target):
    catalog = json.loads(family_app("library", target)["dev/catalog.json"])
    fines = next(rm for context in catalog["contexts"] for rm in context["readModels"] if rm["name"] == "fines")
    assert fines["stateMachine"] == {
        "statusColumn": "status", "initial": "outstanding",
        "states": [{"name": "outstanding", "final": False}, {"name": "paid", "final": True}, {"name": "waived", "final": True}],
        "admits": [{"command": "pay-fine", "from": ["outstanding"], "when": "amount > 0", "to": "paid"},
                   {"command": "waive-fine", "from": ["outstanding"], "when": None, "to": "waived"}]}
    assert fines["columns"][0] == {"name": "id", "type": "string", "identity": True}
    hold = next(command for context in catalog["contexts"] for command in context["commands"] if command["name"] == "place-hold")
    assert hold["fields"][1] == {"name": "heldFor", "type": "string", "feel": {"temporal": None, "values": [""], "rules": ['heldFor = ""']}}


@both
def test_the_catalog_names_the_state_after_every_event_of_a_command(target):
    # evolve takes the events in their order, and a creating event without a transition leads to the initial state
    status = {"status": STRING}
    several = [(name, {**command("job", name, "", {}), "publishes": events}) for name, events in (
        ("open-job", ["job-opened"]), ("finish-job", ["job-started", "job-done"]), ("note-job", ["job-started", "job-noted"]),
        ("look-at-job", ["job-noted"]))]
    machine = {"apiVersion": "schema.esdm.io/state-machine/v1", "kind": "state-machine", "name": "job-lifecycle", "scope": {**SCOPE, "aggregate": "job"},
               "initial": "new", "states": [{"name": "new"}, {"name": "running"}, {"name": "done", "final": True}],
               "transitions": [{"on": "job-started", "to": "running"}, {"on": "job-done", "to": "done"}], "neutral": ["job-noted"],
               "admits": [{"command": name, "from": ["new"]} for name, _ in several]}
    model = model_of(aggregate("job", status), *[event("job", "job-" + kind) for kind in ("opened", "started", "done", "noted")],
                     *[document for _, document in several], machine,
                     read_model("jobs", {"id": STRING, **status}, [at("job", event="job-opened", rule="Insert a row.")]))
    (context,) = json.loads(model_app(model, target)["dev/catalog.json"])["contexts"]
    (jobs,) = context["readModels"]
    assert {a["command"]: a["to"] for a in jobs["stateMachine"]["admits"]} == {
        "open-job": "new", "finish-job": "done", "note-job": "running", "look-at-job": None}


# all derived fields of a batch were held at once: 6 GB for 500 rows with 400 KB of text, at every boot again
@on_postgres
def test_an_upgrade_holds_the_derived_fields_of_few_large_rows_at_once(target):
    with live_app(target, "0009-search-index", events=False) as app:
        got = app.ask("""
from listing import projections
boot("api")
text = " ".join(f"w{n}" for n in range(20_000))
coll("rm_companies").insert_many([{"id": f"c{n}", "name": "N", "city": "O", "branchTitles": [], "description": text, "_position": 1} for n in range(20)])
derived, written, held = type(projections.COMPANIES).derived, [], []
def counted(self, row):
    held.append(row["id"])
    return derived(self, row)
type(projections.COMPANIES).derived = counted
def see(call):
    if call.op == "bulk_write" and call.collection == "rm_companies":
        written.append(len(held))
        held.clear()
on_mongo(see)
readiness.upgrade_rows()
return {"most": max(written), "all": sum(written), "left": coll("rm_companies").count_documents({"_words": {"$exists": False}})}
""")
    assert got == {"most": 5, "all": 20, "left": 0}


# the state object was named like the aggregate, so a field of the same name was overwritten by it
@both
def test_a_field_named_like_its_aggregate_keeps_its_value(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
started()
told = post("/cataloging/catalog-title", {
    "title": "Tschick", "isbn": "1", "authors": "Herrndorf", "genre": "novel", "year": 2010, "subjects": [], "branch": "b", "lat": 51.0,
    "lng": -12.0, "inventoryNumber": "i", "shelfMark": "s"})
return [told.status, [event["data"]["title"] for event in events("library.title.title-cataloged")]]
""")
    assert got == [200, ["Tschick"]]


# a test that names no receiver must never reach a real provider
@both
def test_an_app_of_a_test_calls_no_real_provider(target):
    with live_app(target, "0010-external-systems", events=False) as app:
        got = app.ask("""
import contextlib, io
from shared import external
os.environ["POSTBOX_API_KEY"] = "k"
record_pauses()
asked, real = [], socket.create_connection
def seen(address, *args, **kwargs):
    asked.append(list(address))
    if address[0] != "127.0.0.1":
        raise OSError("not local")
    return real(address, *args, **kwargs)
socket.create_connection = seen
with contextlib.redirect_stdout(io.StringIO()):
    thrown(lambda: external.handle(external.HANDLERS[0], {"id": "c1", "name": "Acme", "email": "a@acme.test"}, "1", lambda index: f"k{index}"))
return [asked, sorted(name for name in os.environ if name.endswith("_BASE_URL"))]
""")
    asked, names = got
    assert asked and all(address == ["127.0.0.1", 1] for address in asked), asked
    assert names == ["MAILER_BASE_URL", "POSTBOX_BASE_URL", "PSP_BASE_URL"]


# an operator reads these lines to see what a receiver answered
@both
def test_every_outbound_attempt_and_round_is_one_line_of_json(target):
    with live_app(target, "0010-external-systems", events=False) as app:
        got = app.ask("""
import contextlib, io
from shared import external
os.environ["POSTBOX_API_KEY"] = "k"
record_pauses()
def lines(url):
    os.environ["POSTBOX_BASE_URL"] = url
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        failed = thrown(lambda: external.handle(external.HANDLERS[0], {"id": "c1", "name": "Acme", "email": "a@acme.test"}, "1", lambda index: f"k{index}"))
    return [failed.transient, [json.loads(line) for line in printed.getvalue().splitlines()]]
return [lines(stand_in(lambda wire: wire.send(500, {})).url), lines(f"http://127.0.0.1:{input}")]
""", free_port())
    (answered, refused) = ([line for line in lines if "externalCall" in line] for _, lines in got)
    assert [transient for transient, _ in got] == [False, True]
    assert answered and all(set(line) == {"externalCall", "attempt", "status"} and line["status"] == 500 for line in answered)
    assert refused and all(set(line) == {"externalCall", "attempt", "status", "error"} and line["status"] == 0 for line in refused)
    for _, lines in got:
        rounds = [line for line in lines if "handler" in line]
        assert [(line["round"], line["of"]) for line in rounds] == [(1, 2), (2, 2)]
        assert all(set(line) == {"handler", "round", "of", "error"} for line in rounds)


# an offer that waits would hold up the loop that reads every other feed of the process
def test_an_offer_never_waits_while_the_runner_is_full():
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=4) as pool:
        runner = keyed.Runner(lambda position, last, passed: None, pool, in_flight=2)
        assert [runner.submit(n, key, lambda: release.wait(5), wait=False) for n, key in ((1, "a"), (2, "b"))] == [True, True]
        assert runner.submit(3, "c", lambda: True, wait=False) is None
        release.set()
        assert runner.submit(3, "c", lambda: True) is True
        runner.drain()
    assert runner.reached == 3


# the poll is only the safety net: a timer fires when it is due, also one armed while the engine waits
@both
def test_the_engine_wakes_at_the_due_time_of_a_timer(target):
    with live_app(target, events=False) as app:
        got = app.ask("""
import datetime as dt
from shared import process_engine
process_engine.TICK_MS = 60_000
pm = LoanWatch()
sent = pm.sends()
pm.started()
wait(500)
opened = OPENED(1)
due = dt.datetime.now(dt.timezone.utc) + dt.timedelta(milliseconds=900)
opened["data"]["remindAt"] = due.isoformat()
pm.handle(opened)
until(lambda: sent, 10_000)
return (dt.datetime.now(dt.timezone.utc) - due).total_seconds()
""")
    assert 0 <= got < 1, got


def test_a_step_leaves_the_record_it_was_given_as_it_is():
    got = ask_app(family_app("library", ESDB), """
import copy
from shared import process_manager
from shared.workers import PROCESS_MANAGERS
definition = PROCESS_MANAGERS[0].definition
def stepped(record, position, kind):
    event = {"id": str(position), "position": position, "type": "library.loan." + kind, "time": "2026-01-01T00:00:00.000Z",
             "data": {"id": "l1", "dueAt": "2026-02-01", "remindAt": "2026-01-20", "readerId": "r", "copyId": "c", "title": "t"}}
    return process_manager.on_event(definition, record, event)
record = stepped(None, 1, "loan-opened").record
before = copy.deepcopy(record)
step = stepped(record, 2, "loan-returned")
return [record == before, step.record != before]
""")
    assert got == [True, True]


def test_a_store_time_without_a_zone_is_utc():
    got = ask_app(family_app("library", ESDB), """
import datetime as dt, os, time
os.environ["TZ"] = "America/Chicago"
time.tzset()
from shared.events import store_time
return store_time(dt.datetime(2026, 1, 31, 12))
""")
    assert got == "2026-01-31T12:00:00.000Z"


SEARCHED = {"name": "find-works", "list": True, "key": "id", "fields": {"id": "text"}, "search": {"fields": [("name", 2.0), ("notes", 1.0)]},
            "params": {"q": {"type": "string"}, "sort": {"type": "string"}, "page": {"type": "integer", "default": 1},
                       "pageSize": {"type": "integer", "default": 50}}}


# a full row was once taken for a candidate of the index by the name of one of its fields
def test_a_row_is_searched_by_its_text_whatever_its_fields_are_called():
    rows = [{"id": "a", "name": "Metallbau Kunz", "notes": "Olda", "_spellings": [], "spellings": {}},
            {"id": "b", "name": "Holzbau", "notes": "Metallbau als Partner", "_words": ["x"], "spellings": {"name": "x"}}]
    status, found = query.run(SEARCHED, rows, {"q": ["metallbau"]})
    assert (status, [row["id"] for row in found["items"]]) == (200, ["a", "b"])
    assert [hit["matchedIn"] for hit in found["hits"]] == [["name"], ["notes"]]
    slim = query.Candidate({"id": "a", "name": "nothing of the query"}, {"name": ({"metallbau"}, set())})
    asked = query.parse_params(SEARCHED, {"q": ["metallbau"]})
    assert [query.answer(SEARCHED, [row], asked)["total"] for row in (slim, dict(slim))] == [1, 0]


# cutting the words of 5,000 rows took a second per page
def test_a_list_without_a_text_to_search_cuts_no_words(monkeypatch):
    cut = []
    real = query._words_with_second
    monkeypatch.setattr(query, "_words_with_second", lambda text: cut.append(text) or real(text))
    rows = [{"id": str(n), "name": f"Metallbau {n}", "notes": "Olda"} for n in range(20)]
    assert query.run(SEARCHED, rows, {})[1]["total"] == 20
    assert cut == []
    query.run(SEARCHED, rows, {"q": ["olda"]})
    assert cut


# the shortcut for ASCII and the translate tables must cut and spell as the plain walk over the characters does
def test_the_fast_word_paths_answer_like_a_walk_over_the_characters():
    def walk(text):
        out = [""]
        for sign in text:
            if unicodedata.category(sign)[0] == "L" or unicodedata.category(sign) == "Nd":
                out[-1] += sign
            elif out[-1]:
                out.append("")
        return [word for word in out if word]

    rng = random.Random(7)
    alphabet = "abcXYZ09 _-.,&/()\u00b2\u00bd\u216b\t\u00e4\u00f6\u00fc\u00df\u00c4\u00e9\u00e7\u00f1\u00d8\u6f22\u0663"
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 16)))
        assert query._cut(text) == walk(text), text
        assert query._strip_marks(text) == "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn"), text
        for table, spelling in ((query._FIRST, query._FIRST_SPELLING), (query._SECOND, query._SECOND_SPELLING)):
            assert query._spell(text, spelling) == "".join(table.get(c, c) for c in text), text


@both
def test_the_boot_makes_an_index_for_every_field_a_query_compares(target):
    with live_app(target, "library", events=False) as app:
        got = app.ask("""
boot()
return {name: sorted(key[0][0] for key in (one["key"] for one in coll(name).index_information().values())) for name in ("rm_loans", "rm_titles")}
""")
    assert {"readerId", "copyId", "status"} <= set(got["rm_loans"]) and {"genre", "authors", "isbn"} <= set(got["rm_titles"])


# criteria with `or` must not hide the events that match one side only from the read of the guard
@both
def test_a_guard_reads_the_events_of_every_side_of_an_or(target):
    vector = json.loads((EXAMPLES[1].parent / "tests/family/vectors/boundary-log.json").read_text())
    example = vector["data"]["models"]["email-change"]
    with live_app(target, example["example"], edits=example["edits"]) as app:
        got = app.ask("""
from shared import boundaries
boot()
changed = {"oldEmail": "a@x", "newEmail": "b@x"}
append("accounts.user.email-changed", "/user/u1", {"id": "u1", **changed})
append("accounts.user.email-changed", "/user/u2", {"id": "u2", "oldEmail": "c@x", "newEmail": "d@x"})
read = {}
for email in ("a@x", "b@x", "e@x"):
    data = {"id": "u9", "email": email, "name": "N", "status": "active"}
    store.guard(boundaries.plan([("accounts.user.registered", data)]), lambda stored: read.update({email: [payload["id"] for _, payload in stored]}))
return read
""")
    assert got == {"a@x": ["u1"], "b@x": ["u1"], "e@x": []}


@both
def test_a_query_for_one_row_reads_that_row_only(target):
    with live_app(target, "todo", events=False) as app:
        got = app.ask("""
reads = on_reads()
boot()
coll("rm_tasks").insert_many([{"id": f"t{n}", "title": f"task {n}", "completed": False, "_position": 1} for n in range(300)])
seen = []
get("/tasks/get-task?id=t7")  # the first answer also looks whether the rows are upgraded
for one in ("t7", "nobody"):
    reads.clear()
    answer = get(f"/tasks/get-task?id={one}")
    seen.append([answer.status, [row["id"] for row in answer.body["items"]], sum(len(read.docs) for read in reads)])
return seen
""")
    assert got == [[200, ["t7"], 1], [200, [], 0]]


@on_postgres
def test_the_processes_of_a_worker_share_fourteen_connections_and_one_listener(target):
    with live_app(target) as app:
        worker = app.manage("worker", APP_ROLE="worker", WORKER_PROCESSES="6")
        got = app.ask("""
import psycopg
from psycopg.conninfo import make_conninfo
ids = [s.id for s in subscriptions()]
until(lambda: coll("subscriptions").count_documents({"_id": {"$in": ids}, "state": "running"}) == len(ids), 90_000)
sql = psycopg.connect(make_conninfo(store.conninfo(), application_name="the test"), autocommit=True)
most = 0
for n in range(60):
    stored_loan("loan-opened", f"l{n}", copyId=f"c{n}", readerId=f"r{n}", remindAt="2099-01-01T00:00:00.000Z", dueAt="2099-02-01T00:00:00.000Z")
    most = max(most, sql.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND application_name <> 'the test'").fetchone()[0])
listeners = sql.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND query LIKE 'LISTEN%'").fetchone()[0]
until(lambda: coll("rm_loans").count_documents({}) == 60, 60_000)
return {"most": most, "listeners": listeners, "rows": coll("rm_loans").count_documents({}), "states": sorted({status(i)["state"] for i in ids})}
""")
        # the one that asks has at most two of its own
        assert got.pop("most") <= 16, worker.output()
        assert got == {"listeners": 1, "rows": 60, "states": ["running"]}, worker.output()


@both
@pytest.mark.parametrize("example", ["0009-search-index", "users", "library"])
def test_every_collection_of_a_read_model_is_made_at_boot(target, example):
    """A first write that makes its collection waits for the disk, and every other lane with it: 13 s were seen."""
    with live_app(target, example) as app:
        missing = app.ask("""
readiness.ensure_indexes()
readiness.ensure_indexes()
models = [model for _, model in readiness.READ_MODELS]
wanted = {m.name for m in models} | {m.name + "_vocabulary" for m in models if m.search} | {m.name + "_deleted" for m in models if m.removes}
return [len(models) > 0, sorted(wanted - set(get_db().list_collection_names()))]
""")
    assert missing == [True, []]
