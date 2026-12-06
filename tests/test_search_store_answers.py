"""A searched list without words (nearest, browse with facets) answered by the MongoDB read store
on both targets: the store filters, counts the facets, ranks by distance and cuts the page, and only the
page's rows reach Python. Measured before: such a query read all 5,000 companies (473-669 KB)
for a page of 15. Each answer must equal the runtime's answer over the whole read model byte for
byte, on rows chosen to break it: distance ties and points under a metre apart around the page
cut, a row at the query point, duplicate, empty and non-string facet items, and names
that sort by their German phone-book copy. Needs ESDM2PYTHON_TEST_MONGO.
"""

from __future__ import annotations

import json
import uuid

import pytest

from support import ADAPTERS, MONGO, files, run_driver, write
from support_d import EVENT

pytestmark = pytest.mark.skipif(not MONGO, reason="ESDM2PYTHON_TEST_MONGO not set")

# (lat, lng) of the query point; rows sit on it, on a ring, and 0.3-1.4 m apart near the cut
POINT = (51.0, -12.0)
ROWS = r'''
import random

def tricky_rows(n=240):
    rnd = random.Random(23)
    names = ["Müller", "Mueller", "muller", "Öl 2", "Öl 10", "zeta", "Zeta", "Ärger", "B&B", "ÄÖÜ ß"]
    districts = ["Olda", "Siegal", "Märkhofener Land", "olda", ""]
    out = []
    for i in range(n):
        if i < 6:
            lat, lng = 51.0, -12.0  # on the point: distance 0, all tied
        elif i < 60:
            # a tight cluster around 1 km: one metre is about 0.000009 degrees of latitude
            lat, lng = 51.009 + (i % 9) * 0.0000027 * rnd.choice([1, 2, 3, 5]), 8.0
        elif i < 80:
            lat, lng = 51.0, -12.0 + 0.0143 * (1 if i % 2 else -1)  # the same distance east and west
        else:
            lat, lng = 50.9 + rnd.random() / 5, 7.9 + rnd.random() / 5
        codes = rnd.choice([["25"], ["25", "25"], [], ["28", "25"], ["29"], ["28", "29", "28"]])
        out.append({
            "slug": f"s{i}", "name": f"{rnd.choice(names)} {rnd.randint(1, 12)}", "city": rnd.choice(["Olda", "Siegal"]),
            "district": rnd.choice(districts), "branchCodes": codes, "branchTitles": ["Metallbearbeitung"],
            "description": "Präzision", "lat": lat, "lng": lng, "listedOn": f"2021-0{rnd.randint(1, 9)}-1{i % 10}",
        })
    return out


CASES = [
    {"sort": ["distance"], "near": ["51.0,-12.0"]},
    {"sort": ["distance"], "near": ["51.0,-12.0"], "pageSize": ["4"]},
    {"sort": ["distance"], "near": ["51.0,-12.0"], "pageSize": ["7"], "page": ["2"]},
    {"sort": ["distance"], "near": ["51.0,-12.0"], "pageSize": ["5"], "page": ["3"]},
    {"sort": ["distance"], "near": ["51.0,-12.0"], "pageSize": ["10"], "page": ["5"]},
    {"sort": ["distance"], "near": ["51.009,-12.0"], "pageSize": ["6"], "page": ["2"]},
    {"sort": ["distance"], "near": ["51.0,-12.0"], "districts": ["Olda", "olda"], "pageSize": ["8"]},
    {"sort": ["distance"], "near": ["51.0,-12.0"], "branch": ["25"], "pageSize": ["3"], "page": ["4"]},
    {"sort": ["distance"], "near": ["51.0,-12.0"], "page": ["99"]},
    {"sort": ["name"], "districts": ["Olda"]},
    {"sort": ["name"], "districts": ["Märkhofener Land", ""], "page": ["2"], "pageSize": ["6"]},
    {"sort": ["name"], "branch": ["28"], "pageSize": ["50"]},
    {"sort": ["-listedOn"], "branch": ["29"], "districts": ["Siegal"]},
    {"near": ["51.0,-12.0"], "pageSize": ["9"]},
    {"sort": ["relevance,name"], "page": ["3"], "pageSize": ["11"]},
    {},
    {"branch": ["nope"]},
]
'''

MONGO_DRIVER = ROWS + EVENT + r'''
import json
from listing import domain, finders, projections
from shared import mongo, query

db = mongo.get_db()
db[projections.COMPANIES_COLLECTION].drop()
projections.prepare()
for i, r in enumerate(tricky_rows()):
    projections.project_companies(event(i + 1, domain.LISTED, {"id": f"c{i:04d}", **r}))
coll = db[projections.COMPANIES_COLLECTION]
for slug, codes in (("s90", ["25", None]), ("s91", [25, "25", None]), ("s92", ["28", 28.0, True]), ("s93", [7, "29", "29"])):
    coll.update_one({"slug": slug}, {"$set": {"branchCodes": codes}})

every = list(coll.find({}, finders._INTERNAL))
read = {"rows": 0}
used = {"facets": 0, "nearest": 0}
COUNTED = {"find": lambda out: out, "page": lambda out: out[0] if out else [], "nearest": lambda out: out[0] if out else []}
for name in ("find", "page", "nearest", "facets"):
    def wrap(real_method, name=name):
        def inner(self, *args, **kwargs):
            out = real_method(self, *args, **kwargs)
            used[name] = used.get(name, 0) + 1
            if name in COUNTED:
                read["rows"] += len(COUNTED[name](out))
            return out
        return inner
    if hasattr(mongo.Rows, name):
        setattr(mongo.Rows, name, wrap(getattr(mongo.Rows, name)))
spec = finders.SPEC_FIND_COMPANIES
cases = []
for params in CASES:
    read["rows"] = 0
    got = json.dumps(finders.find_companies(params), ensure_ascii=False)
    want = json.dumps(query.run(spec, every, params), ensure_ascii=False)
    cases.append({"params": params, "same": got == want, "rows_read": read["rows"]})
print(json.dumps({"cases": cases, "used": used, "total": len(every)}))
'''


def _check(out: dict) -> None:
    differing = [c["params"] for c in out["cases"] if not c["same"]]
    assert not differing, differing
    for case in out["cases"]:
        size = int(case["params"].get("pageSize", ["15"])[0])
        page = int(case["params"].get("page", ["1"])[0])
        # the page, the distance ties at its cut and nothing else; never the whole read model
        assert case["rows_read"] <= page * size + 60, case
        assert case["rows_read"] < out["total"] / 2, case
    assert out["used"]["facets"] > 0 and out["used"]["nearest"] > 0, out["used"]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_mongo_answers_lists_without_words_in_the_store(tmp_path, adapter):
    pytest.importorskip("pymongo")
    app = write(tmp_path, files(adapter, "search"))
    done = run_driver(app, MONGO_DRIVER, {"MONGO_URL": MONGO, "MONGO_DB": "store_" + uuid.uuid4().hex[:8]}, timeout=300)
    assert done.returncode == 0, done.stderr[-3000:]
    _check(json.loads(done.stdout.strip().splitlines()[-1]))
