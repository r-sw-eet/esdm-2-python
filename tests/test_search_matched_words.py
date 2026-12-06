"""A word search over slim candidates in MongoDB, on both targets: the store keeps each word with its search
field and spelling, a candidate brings back only the words a query word can match, and only the
page's rows are read whole. Measured before: a word query read about 370 whole rows (146 KB) and
cut every row's text into words again. Each answer must equal the runtime's answer over the whole
read model byte for byte, for typos, prefixes, second spellings, stemming, synonyms, the verb
prefix cut, facets, ties and pages. Rows an older generator indexed (words without their field)
are indexed again by the upgrade and then answer the same. Needs ESDM2PYTHON_TEST_MONGO.
"""

from __future__ import annotations

import json
import uuid

import pytest

from support import ADAPTERS, MONGO, files, run_driver, write
from support_d import EVENT

pytestmark = pytest.mark.skipif(not MONGO, reason="ESDM2PYTHON_TEST_MONGO not set")

COMMON = r'''
import json, random

def tricky_rows(n=220):
    rnd = random.Random(31)
    names = ["Müller Metallbau", "Mueller & Söhne", "Muller Maschinen", "Maschinenbau Ölpe", "Zerspanung Kunz",
             "Fräserei Groß", "Grosse Fräsen", "Drehteile Straße", "Strasse Bau 2", "Holz 10 KG", "Bearbeitung Ärger",
             "Gießerei Weiß", "Weiss Guss", "Ver-Zinkerei", "Zinkerei Ost", "Café Æon", "Präzisionsteile", "ß"]
    titles = [["Metallbearbeitung"], ["Zerspanung", "Drehen"], ["Fräsen"], ["Gießen", "Zinken"], ["Bauen"], []]
    cities = ["Olda", "Siegal", "Lüdenbracht", "Muenster", "Münster"]
    texts = ["Präzision aus Südwestheide", "Wir fräsen und drehen", "Gießerei mit Tradition", "Zerspanungstechnik",
             "bearbeiten, verzinken, entgraten", "", "Bau und Montage seit 1990", "Straßenbau Müller"]
    out = []
    for i in range(n):
        out.append({
            "slug": f"s{i}", "name": f"{rnd.choice(names)} {rnd.randint(1, 4)}", "city": rnd.choice(cities),
            "district": rnd.choice(["Olda", "Siegal", "Märkhofener Land"]),
            "branchCodes": rnd.choice([["25"], ["25", "28"], [], ["29"]]), "branchTitles": rnd.choice(titles),
            "description": rnd.choice(texts), "lat": 51.0 + (i % 7) * 0.001, "lng": -12.0, "listedOn": f"2021-0{rnd.randint(1, 9)}-1{i % 10}",
        })
    return out


RENAMES = ["Okapiwerk Fräsen", "Zebra Groß", "Müllerei", "Strasse Weiss 3"]
QUERIES = ["okapiwerk", "zebra", "müllerei", "muller", "müller", "mueller", "mul", "mül", "metallbau", "metalbau", "maschinenbou", "frasen", "fräsen",
           "fraesen", "groß", "gross", "strasse", "straße", "zerspanung", "zersp", "giesserei", "weiss", "weiß",
           "verzinken", "zinken", "bearbeiten", "gebauen", "olda siegal", "muller olda", "präzision südwestheide",
           "2", "10 kg", "cafe", "aeon", "æon", "ß", "ss", "lüdenbracht", "munster", "muenster", "xyz", "mü ol",
           "drehen", "drehteile", "fräserei grosse"]
EXTRA = [{}, {"page": ["2"], "pageSize": ["3"]}, {"sort": ["name"]}, {"sort": ["-listedOn"], "pageSize": ["4"]},
         {"districts": ["Olda"]}, {"branch": ["25"], "page": ["2"], "pageSize": ["2"]},
         {"sort": ["distance"], "near": ["51.0,-12.0"], "pageSize": ["5"]}, {"page": ["9"]}]


def cases(spec):
    names = set((spec.get("params") or {}).keys())
    for q in QUERIES:
        for extra in EXTRA:
            params = {"q": [q], **{k: v for k, v in extra.items() if k in names}}
            yield params


def whole(row):
    return "description" in row


def compare(finder, spec, every, run, read):
    out = []
    for params in cases(spec):
        read["whole"] = read["bytes"] = 0
        got = json.dumps(finder(params), ensure_ascii=False)
        want = json.dumps(run(spec, every, params), ensure_ascii=False)
        size = int(params.get("pageSize", ["15"])[0])
        out.append({"params": params, "same": got == want, "whole": read["whole"], "bytes": read["bytes"], "size": size})
    return out
'''

MONGO_DRIVER = COMMON + EVENT + r'''
from listing import domain, finders, projections
from shared import mongo, query

db = mongo.get_db()
for name in (projections.COMPANIES_COLLECTION, projections.COMPANIES_TUNED_COLLECTION):
    db[name].drop()
projections.prepare()
for i, r in enumerate(tricky_rows()):
    listed = event(i + 1, domain.LISTED, {"id": f"c{i:04d}", **r})
    projections.project_companies(listed)
    projections.project_companies_tuned(listed)
for n in range(30):  # a rename rewrites the words of a row that has them
    renamed = event(1000 + n, domain.RENAMED, {"id": f"c{n:04d}", "name": RENAMES[n % len(RENAMES)]})
    projections.project_companies(renamed)
    projections.project_companies_tuned(renamed)

read = {"whole": 0, "bytes": 0}
for method in ("find", "candidates", "page", "nearest"):
    if not hasattr(mongo.Rows, method):
        continue
    def wrap(real, method=method):
        def inner(self, *args, **kwargs):
            out = real(self, *args, **kwargs)
            rows = out[0] if method in ("page", "nearest") and out else out
            for row in rows or []:
                if whole(row):
                    read["whole"] += 1
                read["bytes"] += len(json.dumps(row, ensure_ascii=False, default=str))
            return out
        return inner
    setattr(mongo.Rows, method, wrap(getattr(mongo.Rows, method)))

def every_of(name):
    return list(db[name].find({}, finders._INTERNAL))

result = {"plain": compare(finders.find_companies, finders.SPEC_FIND_COMPANIES, every_of(projections.COMPANIES_COLLECTION), query.run, read),
          "tuned": compare(finders.find_companies_tuned, finders.SPEC_FIND_COMPANIES_TUNED, every_of(projections.COMPANIES_TUNED_COLLECTION), query.run, read)}
upgrade = None
if hasattr(mongo, "SPELLINGS"):
    coll = db[projections.COMPANIES_COLLECTION]
    coll.update_many({}, {"$unset": {mongo.SPELLINGS: ""}})
    stale = coll.count_documents({mongo.SPELLINGS: {"$exists": False}})
    projections.prepare()
    upgrade = {"upgraded": stale - coll.count_documents({mongo.SPELLINGS: {"$exists": False}}), "again": 0,
               "plain": compare(finders.find_companies, finders.SPEC_FIND_COMPANIES, every_of(projections.COMPANIES_COLLECTION), query.run, read)}
result["upgrade"] = upgrade
print(json.dumps(result))
'''


def _check(out: dict, rows: int) -> None:
    for name in ("plain", "tuned"):
        differing = [c["params"] for c in out[name] if not c["same"]]
        assert not differing, (name, differing[:5])
    for name in ("plain", "tuned"):
        for case in out[name]:
            # whole rows for the page alone; before, every candidate came whole (up to all of them)
            assert case["whole"] <= case["size"], case
    assert out["upgrade"] is not None, "no upgrade path for an older generator's words"
    assert out["upgrade"]["upgraded"] == rows and out["upgrade"]["again"] == 0, out["upgrade"]
    differing = [c["params"] for c in out["upgrade"]["plain"] if not c["same"]]
    assert not differing, ("after the upgrade", differing[:5])


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_mongo_word_search_reads_slim_candidates(tmp_path, adapter):
    pytest.importorskip("pymongo")
    app = write(tmp_path, files(adapter, "search"))
    done = run_driver(app, MONGO_DRIVER, {"MONGO_URL": MONGO, "MONGO_DB": "words_" + uuid.uuid4().hex[:8]}, timeout=600)
    assert done.returncode == 0, done.stderr[-3000:]
    _check(json.loads(done.stdout.strip().splitlines()[-1]), 220)
