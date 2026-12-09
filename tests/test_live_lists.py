"""Lists and rows of a generated app on a real MongoDB."""

from __future__ import annotations

import json

import pytest
from family_app import FULL, VECTORS
from live import both, live_app

DIRECTORY = "0008-query-parameters"
SEARCH = "0009-search-index"
USERS = "0007-dynamic-consistency-boundary"
full = pytest.mark.skipif(not FULL, reason="full tier")


def vectors(name: str) -> dict:
    return json.loads((VECTORS / f"{name}.json").read_text())


LIST = """
from listing import projections
model = projections.COMPANIES
def company(one, **over):
    return {"id": one, "slug": one, "name": "Firma " + one, "district": "ML", "branchCodes": [], "listedOn": "2026-01-01", **over}
def apply_listed(n, one, **over):
    projections.project_companies(store_event("directory.company.listed", "/company/" + one, company(one, **over), n))
def apply_renamed(n, one, name):
    projections.project_companies(store_event("directory.company.renamed", "/company/" + one, {"id": one, "name": name}, n))
def stored_row(row, n):
    return {**row, **model.derived(row), "_position": n}
def fill(rows):
    model.rows.delete_many({})
    if rows:
        model.rows.insert_many([stored_row(row, i + 1) for i, row in enumerate(rows)])
def ask(query, request):
    answer = get(f"/listing/{query}" + (f"?{request}" if request else ""))
    if answer.status != 200:
        return {"status": answer.status, "details": answer.body.get("details")}
    return {"ids": [i["id"] for i in answer.body["items"]], "total": answer.body["total"]}
"""
# the answer of a list as 0008 states it, worked out over all rows
SCAN = """
from urllib.parse import parse_qs
from shared.query import sort_copy
def scan(rows, request, sort, size):
    given = parse_qs(request)
    one = lambda name, default=None: given.get(name, [default])[0]
    districts, branches, branch = given.get("districts"), given.get("branches"), one("branch")
    hits = [r for r in rows if (districts is None or r["district"] in districts) and (branch is None or branch in r["branchCodes"])
            and (branches is None or any(c in branches for c in r["branchCodes"]))]
    hits.sort(key=lambda r: r["id"].encode())
    sort = one("sort", sort)
    if sort == "name":
        hits.sort(key=lambda r: (sort_copy(r["name"]).encode(), r["name"].encode()))
    if sort == "-listedOn":
        hits.sort(key=lambda r: r["listedOn"].encode(), reverse=True)
    page, size = int(one("page", 1)), int(one("pageSize", size))
    return {"ids": [r["id"] for r in hits[(page - 1) * size:page * size]], "total": len(hits)}
"""


# blueprint-test: R3-7.query-refusals-name-code-query-and-parameter
@both
def test_a_refused_query_parameter_is_named_with_its_code_and_its_query(target):
    with live_app(target, DIRECTORY, events=False) as app:
        got = app.ask("""
boot()
seen = []
for request in ("page=two", "district=ML"):
    answer = get("/listing/find-companies?" + request)
    seen.append([answer.status, answer.body["error"], isinstance(answer.body["message"], str) and answer.body["message"] != "", answer.body["details"]])
return seen
""")
    assert got == [[400, "INVALID_INPUT", True, {"errorCode": code, "query": "find-companies", "parameter": name}]
                   for code, name in (("INVALID_PARAMETER", "page"), ("UNKNOWN_PARAMETER", "district"))]


# blueprint-test: S3-rows.list-is-filtered-and-cut-in-the-store
@both
def test_a_list_is_filtered_and_cut_in_the_store(target):
    with live_app(target, DIRECTORY, events=False) as app:
        got = app.ask(LIST + SCAN + """
reads = on_reads()
boot()
rows = [company(f"c{i:03}", district=("ML", "SP", "OQ")[i % 3], branchCodes=["X", "Y"] if i % 40 == 7 else ["Y"] if i % 5 == 0 else ["Z"]) for i in range(200)]
fill(rows)
seen = []
for request in ("branch=X", "branches=X&branches=Y", "branches=X&branches=Y&districts=ML&page=2", "page=2"):
    reads.clear()
    answer = ask("find-companies", request)
    seen.append([request, answer == scan(rows, request, "name", 15), answer["total"], sum(len(r.docs) for r in reads if r.collection == "rm_companies")])
return seen
""")
    assert got == [["branch=X", True, 5, 5], ["branches=X&branches=Y", True, 45, 15],
                   # the one document of a page past the end brings the count
                   ["branches=X&branches=Y&districts=ML&page=2", True, 15, 1], ["page=2", True, 200, 15]]


# blueprint-test: S3-rows.list-answers-like-a-scan-for-every-combination
@full
@both
def test_every_combination_of_filter_order_and_page_answers_like_a_scan(target):
    with live_app(target, DIRECTORY, events=False) as app:
        got = app.ask(LIST + SCAN + """
from itertools import product
from urllib.parse import quote
boot()
def given(name, *values):
    return ["", *(f"{name}={v}" for v in values)]
differ, asked = [], 0
for name, rows in input.items():
    fill(rows)
    districts = given("districts", "ML", "SP&districts=OQ", "XX")
    requests = [("find-companies", parts, "name", 15) for parts in product(
        districts, given("branch", "CT-1", "CT-3", "nothing"), given("branches", "CT-1", "CT-2&branches=CT-3"),
        given("sort", "name", "-listedOn"), given("page", 1, 2, 5), given("pageSize", 1, 3, 50))]
    requests += [("map-companies", parts, "", 5000) for parts in product(districts, given("pageSize", 1, 7, 5000))]
    for query, parts, sort, size in requests:
        request = "&".join(p for p in parts if p)
        answer, want = ask(query, request), scan(rows, request, sort, size)
        asked += 1
        if answer != want:
            differ.append([name, query, request, answer, want])
    for row in rows:
        body = get("/listing/get-company-by-slug?slug=" + quote(row["slug"])).body
        if body["total"] != 1 or body["items"] != [row]:
            differ.append([name, row["slug"], body])
return {"differ": differ[:5], "asked": asked}
""", vectors("list")["data"])
    assert got == {"differ": [], "asked": 3 * (4 * 4 * 3 * 3 * 4 * 4 + 4 * 4)}


# blueprint-test: S3-rows.page-and-total-are-one-read
@both
def test_page_and_total_fit_together_while_rows_arrive(target):
    with live_app(target, DIRECTORY, events=False) as app:
        got = app.ask(LIST + """
count = [0]
def arrive(read):
    if count[0] and read.collection == "rm_companies":
        model.rows.insert_one(stored_row(company(f"c{count[0]}"), count[0] + 1))
        count[0] += 1
on_reads(arrive)
boot()
fill([company(f"c{i}") for i in range(5)])
count[0] = 5
seen = []
for _ in range(20):
    answer = ask("find-companies", "pageSize=50")
    seen.append([len(answer["ids"]), answer["total"]])
return {"fit": all(items == total for items, total in seen), "first": seen[0][1], "grew": seen[-1][1] >= 24, "asked": len(seen)}
""")
    assert got == {"fit": True, "first": 5, "grew": True, "asked": 20}


# blueprint-test: S3-rows.row-without-position-takes-the-next-event
@both
def test_a_row_without_a_position_takes_the_next_event(target):
    with live_app(target, DIRECTORY, events=False) as app:
        got = app.ask(LIST + """
boot()
row = stored_row(company("c1"), 0)
del row["_position"]
model.rows.insert_one(row)
apply_renamed(4, "c1", "Neu")
row = model.rows.find_one({"id": "c1"})
return [row["name"], row["_position"], model.rows.count_documents({})]
""")
    assert got == ["Neu", 4, 1]


# blueprint-test: R7-17.absent-parameter-skips-the-literal-comparison
@both
def test_an_absent_parameter_skips_its_comparison_with_a_literal(target):
    data = vectors("list-product")["data"]
    directory = data["models"]["directory"]
    with live_app(target, directory["example"], edits=directory["edits"], events=False) as app:
        got = app.ask(LIST + """
boot()
fill(input)
refused = get("/listing/filter-companies?size=medium")
return {"all": len(ask("filter-companies", "pageSize=24")["ids"]), "small": sorted(ask("filter-companies", "pageSize=24&size=small")["ids"]),
        "refused": [refused.status, refused.body["details"]["errorCode"], refused.body["details"]["parameter"]]}
""", data["rows"])
    small = sorted(r["id"] for r in data["rows"] if r["staff"] < 50)
    assert got == {"all": 24, "small": small, "refused": [400, "INVALID_PARAMETER", "size"]}
    assert 0 < len(small) < 24


# blueprint-test: P1001-2.row-keeps-its-newest-position
@both
def test_an_older_event_handled_again_does_not_set_a_row_back(target):
    with live_app(target, DIRECTORY, events=False) as app:
        got = app.ask(LIST + """
boot()
apply_listed(5, "c1", name="Neu")
row = lambda: model.rows.find_one({"id": "c1"})
before, seen = row(), []
for again in (lambda: apply_listed(3, "c1", name="Alt"), lambda: apply_renamed(3, "c1", "Alt"), lambda: model.delete("c1", 3)):
    again()
    seen.append(row() == before)
return [*seen, row()["_position"], row()["name"], model.rows.count_documents({})]
""")
    assert got == [True, True, True, 5, "Neu", 1]


USER = """
from identity import projections
def registered(n, email):
    projections.project_users(store_event("accounts.user.registered", "/user/u1", {"id": "u1", "email": email, "name": "Uwe"}, n))
def removed(n):
    projections.project_users(store_event("accounts.user.removed", "/user/u1", {"id": "u1", "email": "one@x"}, n))
def row():
    return (coll("rm_users").find_one({"id": "u1"}) or {}).get("email")
"""


# blueprint-test: R7-6.deleted-row-stays-deleted
@both
def test_a_deleted_row_stays_deleted_when_its_insert_is_handled_again(target):
    with live_app(target, USERS, events=False) as app:
        got = app.ask(USER + """
import datetime
boot()
registered(1, "one@x")
seen = [row()]
for again in (lambda: removed(2), lambda: registered(1, "one@x"), lambda: removed(2)):
    again()
    seen.append(row())
kept = [doc for name in get_db().list_collection_names() if name != "derived_fields" for doc in coll(name).find()]
now = datetime.datetime.now(datetime.timezone.utc)
young = [abs((now - datetime.datetime.fromisoformat(doc.pop("at"))).total_seconds()) < 60 for doc in kept]
return {"seen": seen, "kept": kept, "young": young}
""")
    assert got == {"seen": ["one@x", None, None, None], "kept": [{"_id": "u1", "position": 2}], "young": [True]}


# blueprint-test: R7-6.newer-insert-writes-again
@both
def test_a_newer_insert_writes_a_deleted_row_again(target):
    with live_app(target, USERS, events=False) as app:
        got = app.ask(USER + """
boot()
for n, email in ((1, "one@x"), (2, None), (1, "one@x"), (2, None), (3, "three@x")):
    registered(n, email) if email else removed(n)
seen = [row()]
registered(1, "one@x")
return [*seen, row()]
""")
    assert got == ["three@x", "three@x"]


# blueprint-test: R7-6.racing-delete-wins
@both
def test_a_delete_handled_while_an_older_insert_is_written_wins(target):
    with live_app(target, USERS, events=False) as app:
        got = app.ask(USER + """
boot()
seen, ops = [], []
watched = on_mongo(lambda call: ops.append(call.op) if call.collection == "rm_users" else None)
registered(1, "one@x")
watched()
for at in dict.fromkeys(ops):
    coll("rm_users").delete_many({})
    coll("rm_users_deleted").delete_many({})
    raced = []
    def race(call):
        if not raced and call.op == at and call.collection == "rm_users":
            raced.append(1)
            removed(2)
    heal = on_mongo(race)
    registered(1, "one@x")
    heal()
    seen.append([at, len(raced), row()])
return seen
""")
    assert got == [["replace_one", 1, None]]


# blueprint-test: R8-10.redelivered-insert-removes-a-leftover-row
@both
def test_a_redelivered_insert_removes_the_row_a_crash_left_behind(target):
    with live_app(target, USERS, events=False) as app:
        got = app.ask(USER + """
boot()
removed(2)
# a worker ended between its write of the insert and its second look at the deletes
coll("rm_users").insert_one({"id": "u1", "email": "one@x", "name": "Uwe", "revision": "1", "_position": 1})
registered(1, "one@x")
return row()
""")
    assert got is None


# blueprint-test: R8-10.old-deletes-are-forgotten
@both
def test_the_worker_forgets_deletes_older_than_a_day_and_below_the_cursor(target):
    with live_app(target, USERS) as app:
        app.ask("""
import datetime
boot()
for n in range(1, 9):
    append("accounts.user.registered", f"/user/w{n}", {"id": f"w{n}", "email": f"{n}@x", "name": "W"})
started()
done = store.head() - 2
coll("subscriptions").update_one({"_id": "users_1"}, {"$set": {"position": done}})
def at(minutes):
    ago = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1, minutes=minutes)
    return ago.isoformat(timespec="milliseconds").replace("+00:00", "Z")
coll("rm_users_deleted").insert_many([{"_id": "old", "position": done - 1, "at": at(1)}, {"_id": "young", "position": done - 1, "at": at(-10)},
                                      {"_id": "ahead", "position": done + 100, "at": at(1)}])
""")
        worker = app.manage("worker", APP_ROLE="worker")
        got = app.ask("""
left = lambda: [d["_id"] for d in coll("rm_users_deleted").find().sort("_id")]
until(lambda: "old" not in left())
wait(300)
return left()
""")
        assert got == ["ahead", "young"], worker.output()


STATE = """
NAMES = ("rm_companies", "rm_companies_tuned")
def state():
    every = {}
    for name in NAMES:
        every[name] = {"rows": [{k: str(v) if k == "_id" else v for k, v in row.items()} for row in coll(name).find().sort("id")],
                       "indexes": sorted(str([i["key"], i.get("unique", False)]) for i in coll(name).index_information().values()),
                       "words": sorted(d["_id"] for d in coll(name + "_vocabulary").find({"_id": {"$type": "string"}}))}
    every["answers"] = [get("/listing/" + r).body for r in ("find-companies?q=hammerwerk", "find-companies?q=glasblaser",
                        "find-companies?q=ziegelei", "find-companies?sort=name", "find-companies-tuned?q=ziegeleien")]
    return every
"""


# blueprint-test: R7-7.older-rows-are-upgraded-at-boot
@both
def test_rows_of_an_older_release_are_upgraded_at_the_first_boot_only(target):
    with live_app(target, SEARCH, events=False) as app:
        before = app.ask(STATE + """
from listing import projections
boot()
for i, name in enumerate(("Ziegelei", "Hammerwerk", "Glasbläser")):
    one = f"c{i}"
    event = store_event("directory.company.listed", "/company/" + one, {"id": one, "slug": one, "name": name, "city": "Olda", "district": "ML",
        "branchCodes": ["25"], "branchTitles": ["Lager"], "description": "Lohn", "lat": 51, "lng": 7, "listedOn": "2026-01-01"}, i + 1)
    projections.project_companies(event)
    projections.project_companies_tuned(event)
now = state()
for name in NAMES:
    hidden = {f for row in coll(name).find() for f in row if f.startswith("_")} - {"_id", "_position"}
    assert len(hidden) >= 3, hidden
    coll(name).update_many({}, {"$unset": dict.fromkeys(hidden, "")})
    coll(name).drop_indexes()
    coll(name + "_vocabulary").drop()
coll("derived_fields").drop()
return now
""")
        first = app.ask(STATE + "boot()\nreturn state()")
        assert first == before
        assert [len(a["items"]) for a in before["answers"]] == [1, 1, 1, 3, 1]
        second = app.ask(STATE + """
writes = []
on_mongo(lambda call: writes.append([call.op, call.collection]) if call.op in WRITES and call.collection.startswith(NAMES) else None)
boot()
return {"writes": writes, "state": state()}
""")
        assert second == {"writes": [], "state": before}


# blueprint-test: R8-13.deep-near-page-answers
@both
def test_a_deep_page_of_the_nearest_rows_answers(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask("""
boot()
count, name = 210_000, "x" * 40
for start in range(0, count, 30_000):
    coll("rm_companies").insert_many([{"id": f"c{name}{i:06}", "name": name, "lat": 51 + i / 1_000_000, "lng": 7, "city": "Olda", "district": "ML",
                                       "branchCodes": [], "branchTitles": [], "_position": 1} for i in range(start, start + 30_000)])
def ask(page):
    answer = get(f"/listing/find-companies?near=51,7&sort=distance&pageSize=50&page={page}")
    return [answer.status, answer.body.get("total"), [int(r["id"][41:]) for r in answer.body.get("items", [])]]
return [ask(1), ask(4000)]
""")
    assert got == [[200, 210_000, list(range(50))], [200, 210_000, list(range(199_950, 200_000))]]
