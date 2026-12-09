"""The search of a generated app and the vocabulary behind it, on a real MongoDB."""

from __future__ import annotations

import json
import math

import pytest
from family_app import FULL, VECTORS
from live import both, live_app
from stores import seeds

SEARCH = "0009-search-index"
DATA = json.loads((VECTORS / "search.json").read_text())["data"]
full = pytest.mark.skipif(not FULL, reason="full tier")

COMPANIES = """
from listing import projections
def company(one, name, **over):
    return {"id": one, "slug": one, "name": name, "city": "Olda", "district": "ML", "branchCodes": ["25"], "branchTitles": ["Lager"],
            "description": "Lohnfertigung", "lat": 51, "lng": 7, "listedOn": "2026-01-01", **over}
def listed(one, name, **over):
    append("directory.company.listed", "/company/" + one, company(one, name, **over))
def renamed(one, name):
    append("directory.company.renamed", "/company/" + one, {"id": one, "name": name})
def apply_listed(n, one, name, **over):
    projections.project_companies(store_event("directory.company.listed", "/company/" + one, company(one, name, **over), n))
def apply_renamed(n, one, name):
    projections.project_companies(store_event("directory.company.renamed", "/company/" + one, {"id": one, "name": name}, n))
def vocabulary():
    return {d["_id"] for d in coll("rm_companies_vocabulary").find({"_id": {"$type": "string"}})}
def equal():
    words = {w for row in coll("rm_companies").find() for w in row["_words"]}
    return len(words) > 0 and words == vocabulary()
def search(request):
    answer = get("/listing/find-companies?" + request)
    assert answer.status == 200, answer.body
    return answer.body
def found(q):
    return [i["id"] for i in search("q=" + q)["items"]]
"""


# blueprint-test: S3-query.vocabulary-equals-the-words-of-the-rows
@both
def test_the_vocabulary_is_the_set_of_words_of_the_rows(target):
    with live_app(target, SEARCH) as app:
        first = app.ask(COMPANIES + """
boot()
started()
follow("companies_1")
seen = []
def step(*words):
    settled("companies_1")
    seen.append([equal(), *[found(q) for q in words]])
for one, name in (("a", "Hammerwerk"), ("b", "Zahnrad"), ("c", "Ziegelei")):
    listed(one, name)
step("hammerwerk")
listed("a", "Hammerwerk")
step("hammerwerk")
renamed("b", "Kupferschmied")
step("kupferschmied", "zahnrad")
renamed("b", "Brauhaus")
step("brauhaus", "kupferschmied")
return seen
""")
        assert first == [[True, ["a"]], [True, ["a"]], [True, ["b"], []], [True, ["b"], []]]
        restarted = app.ask(COMPANIES + """
coll("rm_companies_vocabulary").insert_one({"_id": "geisterwort"})
coll("rm_companies_vocabulary").delete_one({"_id": "hammerwerk"})
boot()
renamed("c", "Glasbläser")
follow("companies_1")
settled("companies_1")
return [equal(), *[found(q) for q in ("glasblaeser", "glasblaser", "ziegelei", "hammerwerk")], "geisterwort" in vocabulary()]
""")
        assert restarted == [True, ["c"], ["c"], [], ["a"], False]


# blueprint-test: S3-query.vocabulary-holds-under-parallel-renames
@full
@both
def test_40_companies_renamed_side_by_side_keep_the_vocabulary_right(target):
    with live_app(target, SEARCH) as app:
        got = app.ask(COMPANIES + """
boot()
started()
POOL = ["Amboss", "Bohrer", "Cutter", "Dreher", "Eisen", "Feile", "Gewinde"]
for i in range(40):
    listed(f"c{i}", POOL[i % 7])
done, answers = threading.Event(), []
def slow(call):  # a word may come back between the look at the rows and the delete
    if call.op == "delete_one" and call.collection == "rm_companies_vocabulary":
        time.sleep(0.01)
on_mongo(slow)
def searching():
    while not done.is_set():
        answers.extend(get("/listing/find-companies?q=" + q).status for q in POOL)
running = [background(searching) for _ in range(3)]
follow("companies_1")
rounds = []
for step in range(11):
    for i in range(40):
        # each Wander word is in one row and moves on to the next one, so one lane drops it while another takes it
        renamed(f"c{i}", f"{POOL[(i + step * 3) % 7]} Wander{(i - step) % 40}" + (f" Letzte{i}" if step == 10 else f" Runde{step}{i % 3}"))
    rounds.append([settled("companies_1", 60_000), equal()])
done.set()
until(lambda: all(r.done for r in running))
rows = list(coll("rm_companies").find())
return {"wrong": [r for r in rounds if r != [True, True]], "failed": [s for s in answers if s != 200], "searched": len(answers) > 0, "rows": len(rows),
        "ids": len({r["id"] for r in rows}), "last": all(r["name"].endswith("Letzte" + r["id"][1:]) for r in rows),
        "old": [w for w in vocabulary() if w.startswith("runde")], "found": found("letzte7")[0]}
""")
    assert got == {"wrong": [], "failed": [], "searched": True, "rows": 40, "ids": 40, "last": True, "old": [], "found": "c7"}


RANDOM_FAILURES = COMPANIES + """
boot()
POOL, IDS = ["Amboss", "Bohrer", "Cutter", "Dreher", "Eisen"], ["a", "b", "c"]
def drawn(seed):
    x = [seed]
    def pick(n):
        x[0] = x[0] * 48271 % 2147483647
        return x[0] % n
    for _ in range(10):
        pick(1)
    return pick
# each lane draws its faults on its own, so a seed gives the same ones again
lane = threading.local()
def faulty(op):
    real = getattr(type(coll("x")), op)
    def call(self, *args, **kwargs):
        pick = getattr(lane, "pick", None)
        if pick is None:
            return real(self, *args, **kwargs)
        fault = pick(12)
        if fault == 0:
            raise lost_read_store()
        answer = real(self, *args, **kwargs)
        if fault == 1:
            raise lost_read_store()
        wait(pick(2))
        return answer
    setattr(type(coll("x")), op, call)
for op in ("update_one", "replace_one", "bulk_write", "delete_one", "find_one"):
    faulty(op)
def worked(writes, pick):
    lane.pick = pick
    for w in writes:
        while True:
            try:
                (apply_listed if w["again"] else apply_renamed)(w["n"], w["id"], w["name"])
                break
            except AutoReconnect:
                pass
    lane.pick = None
broken = []
for seed in input:
    pick = drawn(seed)
    coll("rm_companies").delete_many({})
    coll("rm_companies_vocabulary").delete_many({"_id": {"$type": "string"}})
    coll("rm_companies_vocabulary").update_one({"_id": 0}, {"$inc": {"version": 1}}, upsert=True)
    plan, n = [], 0
    for one in IDS:
        writes = []
        for i in range(5):
            n += 1
            writes.append({"id": one, "n": n, "again": i == 0 or pick(4) == 0, "name": POOL[pick(5)] + " " + POOL[pick(5)]})
        plan.append(writes)
    failed = [e for e in together(*[lambda w=w, i=i: worked(w, drawn(seed * 3 + i)) for i, w in enumerate(plan)]) if e is not None]
    names = {row["id"]: row["name"] for row in coll("rm_companies").find()}
    right = coll("rm_companies").count_documents({}) == 3 and all(names.get(w[-1]["id"]) == w[-1]["name"] for w in plan)
    if failed or not right or not equal() or any(sorted(found(q)) != [i for i in IDS if q in names[i]] for q in POOL):
        broken.append([seed, [repr(e) for e in failed]])
return broken
"""


# blueprint-test: S3-query.vocabulary-holds-under-random-failures
@full
@both
def test_the_vocabulary_holds_under_random_failures(target):
    with live_app(target, SEARCH, events=False) as app:
        drawn = seeds(400)
        broken = [one for i in range(0, len(drawn), 100) for one in app.ask(RANDOM_FAILURES, drawn[i:i + 100])]
    assert broken == [], f"failing seeds, run one with ESDM_TEST_SEED: {broken}"


# blueprint-test: S3-query.vocabulary-is-read-once-per-version
@both
def test_a_search_reads_the_vocabulary_once_per_version(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask(COMPANIES + """
reads = on_reads()
boot()
apply_listed(1, "a", "Hammer Werk")
apply_listed(2, "b", "Zahnrad")
def searches(times, q):
    reads.clear()
    ids = {tuple(found(q)) for _ in range(times)}
    words = [r for r in reads if r.collection == "rm_companies_vocabulary" and r.command["filter"] != {"_id": 0}]
    return [len(words), len([r for r in reads if r.op == "distinct"]), [list(i) for i in ids]]
first = searches(5, "hammer")
apply_renamed(3, "a", "Werk Hammer")
same = searches(2, "hammer")
apply_renamed(4, "a", "Werk Amboss")
return [first, same, searches(2, "amboss")]
""")
    assert got == [[1, 0, [["a"]]], [0, 0, [["a"]]], [1, 0, [["a"]]]]


# blueprint-test: S3-query.refused-row-write-changes-no-words
@both
def test_a_write_the_position_guard_refuses_adds_no_words(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask(COMPANIES + """
boot()
apply_listed(2, "a", "Altwort")
apply_renamed(5, "a", "Neuwort")
state = lambda: [coll("rm_companies").find_one({"id": "a"}, {"_id": 0}), sorted(vocabulary())]
before = state()
apply_renamed(3, "a", "Altwort")
apply_listed(3, "a", "Altwort")
row, words = state()
return {"same": before == [row, words], "position": row["_position"], "name": row["name"], "words": [w for w in words if w.endswith("wort")]}
""")
    assert got == {"same": True, "position": 5, "name": "Neuwort", "words": ["neuwort"]}


# blueprint-test: S3-query.failed-vocabulary-write-is-repeated
@both
def test_a_vocabulary_write_that_failed_once_is_repeated(target):
    with live_app(target, SEARCH) as app:
        got = app.ask(COMPANIES + """
boot()
started()
follow("companies_1")
listed("a", "Zahnrad")
settled("companies_1")
rows_then = []
def lose(call):
    if call.collection == "rm_companies_vocabulary" and call.op in WRITES and not rows_then:
        rows_then.append(coll("rm_companies").find_one({"id": "a"})["name"])
        raise lost_read_store()
on_mongo(lose)
renamed("a", "Brauhaus")
settled("companies_1")
return {"row": rows_then, "equal": equal(), "words": sorted(vocabulary() & {"zahnrad", "brauhaus"})}
""")
    assert got == {"row": ["Brauhaus"], "equal": True, "words": ["brauhaus"]}


def sample() -> list[list[str]]:
    requests = []
    for one in DATA["sample"]:
        query, _, rest = one["case"].partition(".")
        parts = []
        for part in rest.split(".") if rest else []:
            if part.startswith(("q=", "districts=", "branch=")):
                parts.append(part)
            else:
                parts[-1] += "." + part
        parts += [DATA["orders"][query][one["order"]], DATA["pages"][query][one["page"]]]
        requests.append([query, "&".join(p for p in parts if p)])
    return requests


# blueprint-test: S3-query.narrowed-search-answers-like-a-scan
@both
def test_a_search_answers_like_a_scan_over_all_rows_and_reads_only_its_page_whole(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask("""
from django.http import QueryDict
from listing import finders, projections
from shared.query import run
reads = on_reads()
boot()
for i, row in enumerate(input["rows"]):
    event = store_event("directory.company.listed", "/company/" + row["id"], row, i + 1)
    projections.project_companies(event)
    projections.project_companies_tuned(event)
tuned = [{f: row.get(f) for f in input["tuned"]} for row in input["rows"]]
differ, words = [], 0
for query, request in input["requests"]:
    own = query.endswith("-tuned")
    given = dict(QueryDict(request).lists())
    _, want = run(finders.SPEC_FIND_COMPANIES_TUNED if own else finders.SPEC_FIND_COMPANIES, tuned if own else input["rows"], given)
    reads.clear()
    answer = get(f"/listing/{query}?{request}")
    whole = sum("description" in doc for read in reads for doc in read.docs)
    if answer.status != 200 or answer.body != json.loads(json.dumps(want)) or whole != len(want["items"]):
        differ.append([query, request, whole, answer.body, want])
    words += "q" in given
return {"differ": differ[:3], "asked": len(input["requests"]), "words": words > 20}
""", {"rows": DATA["rows"], "tuned": DATA["tunedFields"], "requests": [*sample(), ["find-companies", "q=ohler"]]})
    assert got == {"differ": [], "asked": 45, "words": True}


# blueprint-test: S3-query.distance-without-near-reads-nothing
@both
def test_a_sort_by_distance_without_a_point_is_refused_before_any_read(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask("""
reads = on_reads()
boot()
get("/listing/find-companies")  # the first answer also looks whether the rows are upgraded
reads.clear()
answer = get("/listing/find-companies?sort=distance")
return [answer.status, answer.body["details"]["errorCode"], answer.body["details"]["parameter"], len(reads)]
""")
    assert got == [400, "INVALID_PARAMETER", "near", 0]


# blueprint-test: S3-query.nearest-page-is-right-on-ties
@both
def test_rows_at_one_distance_are_on_the_right_page(target):
    # the ids of the tied rows run against their distance below one meter
    rows = [[f"t{29 - i}", 51 + 0.01 + i * 1e-8] if 10 <= i < 20 else [f"r{i + 10}", 51 + i * 0.0008] for i in range(30)]
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask(COMPANIES + """
boot()
for i, (one, lat) in enumerate(input):
    apply_listed(i + 1, one, "Firma", lat=lat)
pages = [search(f"sort=distance&near=51,7&page={page}") for page in (1, 2)]
return [[p["total"], [[i["id"], h["distance"]] for i, h in zip(p["items"], p["hits"], strict=True)]] for p in pages]
""", rows)
    meters = [(math.floor(2 * 6371000 * math.asin(math.sin((lat - 51) * math.pi / 360)) + 0.5), one) for one, lat in rows]
    order = [[one, m] for m, one in sorted(meters)]
    tied = [n for n, (one, _) in enumerate(order) if one.startswith("t")]
    assert len({order[n][1] for n in tied}) == 1 and tied[0] < 15 <= tied[-1]
    assert got == [[30, order[:15]], [30, order[15:]]]


# blueprint-test: R12-1.row-without-a-point-comes-last
@both
def test_a_row_without_a_point_comes_after_all_rows_with_one(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask(COMPANIES + """
boot()
# a null that is read as 0 would be the nearest
points = {"c1": {"lat": 2, "lng": 7}, "c2": {}, "c3": {"lat": 1.5, "lng": 7}, "c4": {"lat": None, "lng": 7}, "c5": {"lat": 0.5}}
for n, (one, point) in enumerate(points.items()):
    row = {name: value for name, value in company(one, "Stahl " + one).items() if name not in ("id", "lat", "lng")}
    projections.COMPANIES.insert(one, row | point, n + 1)
def asked(request):
    answer = get("/listing/find-companies?near=0.5,7&" + request)
    if answer.status != 200:
        return [answer.status]
    return [answer.body["total"], [[i["id"], "distance" in h] for i, h in zip(answer.body["items"], answer.body["hits"], strict=True)]]
return {"distance": [[asked(f"sort=distance{q}&pageSize={rest}") for rest in ("50", "2", "2&page=2", "2&page=3", "2&page=4")] for q in ("", "&q=stahl")],
        "name": [asked("sort=name" + q) for q in ("", "&q=stahl")]}
""")
    by_distance = [["c3", True], ["c1", True], ["c2", False], ["c4", False], ["c5", False]]
    pages = [[5, by_distance], [5, by_distance[:2]], [5, by_distance[2:4]], [5, by_distance[4:]], [5, []]]
    assert got == {"distance": [pages] * 2, "name": [[5, sorted(by_distance)]] * 2}


CHANGED_PAGE = COMPANIES + """
change = []
def between(call):
    # the page is read by the keys of its rows, after the scoring
    if change and call.op == "find" and call.collection == "rm_companies" and "'id': {'$in'" in str(call.args[0]):
        change.pop()()
boot()
on_mongo(between)
for n, one, name in ((1, "a", "Hammer Eins"), (2, "b", "Hammer Zwei"), (3, "c", "Hammer Zwölf")):
    apply_listed(n, one, name)
def asked(request, act):
    change.append(act)
    body = search(request)
    return {"hooked": not change, "total": body["total"], "items": [i["id"] for i in body["items"]], "hits": len(body["hits"]),
            "facets": body["facets"], "hidden": any(name.startswith("_") for i in body["items"] for name in i)}
"""
SCORED = {"district": [{"value": "ML", "count": 3}], "branchCodes": [{"value": "25", "count": 3}]}


# blueprint-test: R7-5.row-that-stops-matching-leaves-the-page
@both
def test_a_row_that_stops_matching_leaves_the_page_with_its_hit(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask(CHANGED_PAGE + """
# the third company matches in its city too, so a hit that moved by one shows
apply_listed(4, "c", "Hammer Zwölf", city="Hammer")
answer = asked("q=hammer&sort=name", lambda: apply_renamed(5, "b", "Ziegelei"))
apply_renamed(6, "b", "Hammer Zwei")
change.append(lambda: apply_renamed(7, "b", "Ziegelei"))
body = search("q=hammer&sort=name")
return {**answer, "pairs": [[i["id"], h["matchedIn"]] for i, h in zip(body["items"], body["hits"], strict=True)]}
""")
    assert got == {"hooked": True, "total": 3, "items": ["a", "c"], "hits": 2, "facets": SCORED, "hidden": False,
                   "pairs": [["a", ["name"]], ["c", ["name", "city"]]]}


# blueprint-test: R7-5.row-that-left-the-filter-leaves-the-page
@both
def test_a_row_that_left_the_filter_leaves_the_page(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask(CHANGED_PAGE + """
word = asked("q=hammer&sort=name&districts=ML", lambda: apply_listed(4, "b", "Hammer Zwei", district="SP"))
apply_listed(5, "b", "Hammer Zwei")
return [word, asked("sort=distance&near=51,7&districts=ML", lambda: apply_listed(6, "b", "Hammer Zwei", district="SP"))]
""")
    assert got == [{"hooked": True, "total": 3, "items": ["a", "c"], "hits": 2, "facets": SCORED, "hidden": False}] * 2


# blueprint-test: R7-5.removed-row-leaves-the-page
@both
def test_a_removed_row_leaves_the_page_and_a_changed_one_that_still_matches_stays(target):
    with live_app(target, SEARCH, events=False) as app:
        got = app.ask(CHANGED_PAGE + """
def act():
    coll("rm_companies").delete_one({"id": "b"})
    apply_listed(4, "c", "Hammer Zwölf", description="Neu beschrieben")
change.append(act)
body = search("q=hammer&sort=name")
return {"hooked": not change, "total": body["total"], "hits": len(body["hits"]), "items": [[i["id"], i["description"]] for i in body["items"]]}
""")
    assert got == {"hooked": True, "total": 3, "hits": 2, "items": [["a", "Lohnfertigung"], ["c", "Neu beschrieben"]]}
