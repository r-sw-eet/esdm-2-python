"""A list page and its total come from one read of the MongoDB read store, on both targets. Two
reads (count, then find) let a row projected in between show up in the page but not in the total:
a polled list saw two quotes under `total: 1`. The stand-in collection projects one more row after
every read, so any answer assembled from two reads disagrees with itself. Needs ESDM2PYTHON_TEST_MONGO.
"""

from __future__ import annotations

import json
import uuid

import pytest

from support import ADAPTERS, MONGO, files, run_driver, write
from support_d import EVENT

pytestmark = pytest.mark.skipif(not MONGO, reason="ESDM2PYTHON_TEST_MONGO not set")

DRIVER = EVENT + r'''
import json
from listing import domain, finders, projections
from shared import mongo

db = mongo.get_db()
db[projections.COMPANIES_COLLECTION].drop()
projections.prepare()
landed = {"n": 0}


def land():
    landed["n"] += 1
    n = landed["n"]
    projections.project_companies(event(n, domain.LISTED, {
        "id": f"c{n:04d}", "slug": f"s{n}", "name": f"Firma {n}", "city": "Olda", "district": "Olda",
        "branchCodes": ["25"], "branchTitles": ["Metallbearbeitung"], "description": "x",
        "lat": 51.0 + n / 1000, "lng": -12.0, "listedOn": "2021-01-01",
    }))


class Racing:
    """The real collection, with a concurrent projection landing right after each read."""

    def __init__(self, real):
        self.real = real

    def __getattr__(self, name):
        method = getattr(self.real, name)
        if name not in ("count_documents", "find", "aggregate", "distinct", "find_one"):
            return method

        def read(*args, **kwargs):
            out = method(*args, **kwargs)
            if name == "aggregate":
                out = iter(list(out))
            if name != "find":
                land()
            return out
        return read


class Db:
    def __getitem__(self, name):
        return Racing(db[name])


for _ in range(3):
    land()
finders.get_db = lambda: Db()
answers = []
for params in ({"sort": ["name"], "pageSize": ["50"]}, {"sort": ["distance"], "near": ["51.0,-12.0"], "pageSize": ["50"]}):
    status, body = finders.find_companies(params)
    answers.append({"params": params, "status": status, "items": len(body["items"]), "total": body["total"]})
far = []
for params in ({"sort": ["name"], "page": ["99999999999999999999"]}, {"sort": ["distance"], "near": ["51.0,-12.0"], "page": ["99999999999999999999"]}):
    status, body = finders.find_companies(params)
    far.append({"params": params, "status": status, "items": len(body["items"]), "total": body["total"]})
print(json.dumps({"answers": answers, "far": far, "landed": landed["n"]}))
'''


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_page_and_its_total_agree_while_rows_land(tmp_path, adapter):
    pytest.importorskip("pymongo")
    app = write(tmp_path, files(adapter, "search"))
    done = run_driver(app, DRIVER, {"MONGO_URL": MONGO, "MONGO_DB": "store_" + uuid.uuid4().hex[:8]}, timeout=300)
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    for answer in out["answers"]:
        assert answer["status"] == 200 and answer["items"] == answer["total"], answer
    # a page past any 64-bit offset is an empty page with the count, not a store error
    for answer in out["far"]:
        assert answer["status"] == 200 and answer["items"] == 0 and answer["total"] >= 5, answer
