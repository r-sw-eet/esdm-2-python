"""The rows of an older release: how the worker gives them the derived fields of this one, and what the api does meanwhile."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from live import both, free_port, live_app, opened

SEARCH = "0009-search-index"
ROWS = 1_250
PRELUDE = """
import re
from listing import projections
model = projections.COMPANIES
rows = model.rows
mark = lambda: coll("derived_fields").find_one({"_id": "rm_companies"})
def older(count):
    '''Rows as an older release left them: the columns, a position, and none of the derived fields.'''
    ids = [f"c{i:06}" for i in range(count)]
    return [{"id": one, "slug": one, "name": "Ziegelei " + one, "city": "Olda", "district": "ML", "branchCodes": ["25"], "branchTitles": ["Lager"],
             "description": "Lohn", "lat": 51, "lng": 7, "listedOn": "2026-01-01", "_position": 1} for one in ids]
lacking = lambda: rows.count_documents({"_sort_name": {"$exists": False}})
def counted():
    '''The rows the upgrade computes derived fields for.'''
    seen, real = [], type(model).derived
    def derived(self, row):
        seen.append(row["id"])
        return real(self, row)
    type(model).derived = derived
    return seen
"""


# blueprint-test: R8-2.matching-mark-reads-no-rows
@both
def test_a_start_whose_mark_matches_reads_no_row(target):
    # the words of the vocabulary are compared with the index of the rows, without a row
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask(PRELUDE + """
boot("api")
rows.insert_many(older(input))
read = counted()
readiness.upgrade_rows()
first = len(read)
read.clear()
calls = []
on_mongo(lambda call: calls.append(call.op) if call.op in READS and call.collection in ("rm_companies", "rm_companies_tuned") else None)
readiness.upgrade_rows()
second = {"derived": len(read), "reads": sorted(set(calls))}
told = get_db().command("explain", {"distinct": "rm_companies", "key": "_words"}, verbosity="executionStats")["executionStats"]
return {"first": first, "left": lacking(), "second": second, "distinct": told["totalDocsExamined"], "definition": mark()["definition"] == model.definition,
        "open": "upgrading" in mark()}
""", ROWS)
    assert got == {"first": ROWS, "left": 0, "second": {"derived": 0, "reads": ["distinct"]}, "distinct": 0,
                   "definition": True, "open": False}


# blueprint-test: R8-2.interrupted-upgrade-goes-on
@both
def test_an_upgrade_that_broke_off_goes_on_where_it_stopped(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask(PRELUDE + """
boot("api")
rows.insert_many(older(input))
writes = []
def see(call):
    if call.op == "bulk_write" and call.collection == "rm_companies":
        writes.append(1)
        if len(writes) == 3:
            raise lost_read_store()
heal = on_mongo(see)
broke = thrown(readiness.upgrade_rows) is not None
heal()
left, open_, read = lacking(), "definition" not in mark(), counted()
readiness.upgrade_rows()
return {"broke": broke, "left": left, "open": open_, "again": len(read), "end": lacking(), "logs": len(logged("info", "rm_companies")) > 1}
""", ROWS)
    assert got == {"broke": True, "left": 250, "open": True, "again": 250, "end": 0, "logs": True}


# blueprint-test: R8-2.other-definition-is-upgraded
@both
def test_rows_of_another_definition_are_upgraded_from_the_first_one_on(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask(PRELUDE + """
boot("api")
rows.insert_many([{**row, **{name: ["other"] for name in model.derived(row)}, "_sort_name": "other"} for row in older(3)])
after = rows.find_one({"id": "c000002"})["_id"]
coll("derived_fields").replace_one({"_id": "rm_companies"}, {"definition": "older", "upgrading": {"definition": "another", "after": after}}, upsert=True)
readiness.upgrade_rows()
return {"stale": rows.count_documents({"_sort_name": "other"}), "found": len(get("/listing/find-companies?q=ziegelei").body["items"]),
        "definition": mark()["definition"] == model.definition}
""")
    assert got == {"stale": 0, "found": 3, "definition": True}


# blueprint-test: R8-2.row-written-meanwhile-is-kept
@both
def test_a_row_that_a_projection_writes_during_the_upgrade_is_kept(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask(PRELUDE + """
boot("api")
rows.insert_many(older(3))
data = {k: v for k, v in older(1)[0].items() if k != "_position"}
done = []
def see(call):
    if not done and call.op == "bulk_write" and call.collection == "rm_companies":
        done.append(1)
        projections.project_companies(store_event("directory.company.listed", "/company/" + data["id"], {**data, "name": "Hammerwerk"}, 9))
on_mongo(see)
readiness.upgrade_rows()
row = rows.find_one({"id": data["id"]})
return {"done": len(done), "name": row["name"], "position": row["_position"], "words": "hammerwerk" in row["_words"] and "ziegelei" not in row["_words"],
        "sort": row["_sort_name"], "left": lacking()}
""")
    assert got == {"done": 1, "name": "Hammerwerk", "position": 9, "words": True, "sort": "hammerwerk", "left": 0}


# blueprint-test: R8-2.two-workers-upgrade-at-once
@both
def test_two_workers_may_upgrade_the_same_rows_at_once(target):
    with live_app(target, SEARCH, events=False) as app:
        app.ask(PRELUDE + 'boot("api")\nrows.insert_many(older(input))', ROWS)
        body = PRELUDE + 'boot()\nreturn [lacking(), mark()["definition"] == model.definition, "upgrading" in mark()]'
        with ThreadPoolExecutor(2) as pool:
            got = list(pool.map(lambda _: app.ask(body), range(2)))
    assert got == [[0, True, False]] * 2


# blueprint-test: R12-2.upgrade-of-large-rows-ends
@both
def test_an_upgrade_of_rows_above_the_size_of_one_request_ends(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask(PRELUDE + """
import bson
import hashlib
own = lambda one: hashlib.sha256(one.encode()).hexdigest()[:16]
words = [f"w{i:06}" for i in range(50_000)]
large = [{**row, "description": " ".join([*words[:-1], own(row["id"])])} for row in older(60)]
boot("api")
for row in large:
    rows.insert_one(row)
before = {"mark": mark(), "lacking": lacking(), "large": min(len(row["description"]) for row in large) >= 400_000}
readiness.upgrade_rows()
derived = sum(len(bson.encode({name: row[name] for name in ("_words", "_spellings")})) for row in rows.find({}, {"_words": 1, "_spellings": 1}))
return {"before": before, "left": lacking(), "above": derived > 16 * 1024 * 1024, "finished": mark() == {"_id": "rm_companies", "definition": model.definition},
        "found": [[i["id"] for i in get("/listing/find-companies?q=" + word).body["items"]] for word in (own(large[-1]["id"]), own(large[0]["id"]))]}
""")
    assert got.pop("before") == {"mark": None, "lacking": 60, "large": True}
    assert got == {"left": 0, "above": True, "finished": True, "found": [["c000059"], ["c000000"]]}


# blueprint-test: R8-2.api-waits-for-the-mark
@both
def test_the_api_answers_starting_until_the_worker_has_upgraded_the_rows(target):
    paths = [("/health", None), ("/listing/find-companies?q=x", None), ("/listing/no-such-query", None), ("/directory/list-company", b"{}"),
             ("/_dev/catalog", None)]
    with live_app(target, SEARCH) as app:
        app.ask('boot("api")')
        port = free_port()
        api = opened(app, port, APP_ROLE="api")

        def ask(path: str, body: bytes | None) -> list:
            request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", body, {"content-type": "application/json"})
            for _ in range(100):
                try:
                    with urllib.request.urlopen(request, timeout=10) as answer:
                        return [answer.status, None]
                except urllib.error.HTTPError as refused:
                    text = refused.read()
                    return [refused.code, json.loads(text).get("details", {}).get("errorCode") if text.startswith(b"{") else None]
                except OSError:
                    time.sleep(0.1)
            return ["no answer", api.output()]

        assert [ask(*path) for path in paths] == [[200, None], *[[503, "STARTING"]] * 4]
        app.ask("boot()\nstarted()")
        after = [ask(*path)[0] for path in paths]
    assert after[:2] == [200, 200] and 503 not in after[:4], after
