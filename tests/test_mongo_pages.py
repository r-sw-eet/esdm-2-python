"""A sorted list is paged in MongoDB, on both targets, against a real Mongo: every page and total
equals the runtime's answer over the whole read model, rows folded before the sort copies existed
get them at startup, the store (not the runtime) cuts each page, and a name page is read through
the sort-copy index. Needs ESDM2PYTHON_TEST_MONGO."""

from __future__ import annotations

import json
import uuid

import pytest

from support import ADAPTERS, MONGO, files, run_driver, write
from support_d import EVENT

pytestmark = pytest.mark.skipif(not MONGO, reason="ESDM2PYTHON_TEST_MONGO not set")

DRIVER = EVENT + r'''
import json, random
from listing import domain, finders, projections
from shared import mongo, query

db = mongo.get_db()
db[projections.COMPANIES_COLLECTION].drop()
projections.prepare()
rnd = random.Random(5)
names = ["Müller", "Mueller", "Öl 2", "Öl 10", "zeta", "Zeta", "alpha", "Ärger", "", "B&B"]
for i in range(140):
    projections.project_companies(event(i + 1, domain.LISTED, {
        "id": f"c{rnd.randint(0, 999):03d}-{i}", "slug": f"s{i}", "name": f"{rnd.choice(names)} {rnd.randint(1, 30)}",
        "district": rnd.choice(["Olda", "Siegal"]), "branchCodes": ["25"], "listedOn": f"2021-0{rnd.randint(1, 9)}-1{i % 10}"}))
coll = db[projections.COMPANIES_COLLECTION]
coll.update_many({"slug": {"$in": ["s1", "s2", "s3"]}}, {"$unset": {"_sort_name": "", "_sort_id": ""}})
projections.prepare()  # an older deployment's rows get their sort copies
paged = []
real_page = mongo.Rows.page
def counting(self, *args):
    found = real_page(self, *args)
    paged.append(found is not None)
    return found
mongo.Rows.page = counting
every = list(coll.find({}, finders._INTERNAL))
spec = finders.SPEC_FIND_COMPANIES
cases = []
for params in ({"sort": ["name"]}, {"sort": ["-name"], "page": ["3"], "pageSize": ["7"]}, {"sort": ["-listedOn"]},
               {"sort": ["listedOn"], "districts": ["Olda"], "page": ["2"]}, {"page": ["40"]}, {}):
    got = finders.find_companies(params)
    cases.append({"params": params, "same": got == query.run(spec, every, params), "items": len(got[1].get("items", [])),
                  "total": got[1].get("total")})
# the plan of a name page: the sort-copy index serves the order, no in-memory sort of the collection
sort = [("_sort_name", 1), ("name", 1), ("_sort_id", 1), ("id", 1)]
plan = json.dumps(coll.find({}).sort(sort).skip(30).limit(15).explain()["queryPlanner"]["winningPlan"])
print(json.dumps({"cases": cases, "paged": paged, "plan": plan}))
'''


@pytest.fixture(scope="module", params=ADAPTERS, ids=lambda a: a.__name__)
def result(request, tmp_path_factory) -> dict:
    pytest.importorskip("pymongo")
    app = write(tmp_path_factory.mktemp("pages"), files(request.param, "directory"))
    done = run_driver(app, DRIVER, {"MONGO_URL": MONGO, "MONGO_DB": "pages_" + uuid.uuid4().hex[:8]}, timeout=120)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_store_page_equals_the_runtime_answer(result):
    # catches an ESDB list that loads and sorts the whole collection in Python (130 ms a page at
    # 2000 rows), or a Mongo order that differs from the runtime's (umlauts, digits, ties)
    assert all(case["same"] for case in result["cases"]), result["cases"]
    assert any(case["total"] > case["items"] > 0 for case in result["cases"])
    assert result["paged"] and all(result["paged"]), result["paged"]


def test_a_name_page_reads_the_sort_copy_index(result):
    # catches a sort the index cannot serve: then every page sorts the whole collection in memory
    assert '"IXSCAN"' in result["plan"], result["plan"]
    assert '"SORT"' not in result["plan"], result["plan"]
