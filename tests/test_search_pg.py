"""The search read model of the PostgreSQL target, end to end against real stores: commands append
to the `eventstore` table, the worker folds the events into MongoDB, the vocabulary the store
reads holds the distinct stored words, and every searched, faceted and nearest answer equals the
runtime's answer over the whole read model. Needs ESDM2PYTHON_TEST_PG and ESDM2PYTHON_TEST_MONGO."""

from __future__ import annotations

import json

import pytest

from esdm2python.adapters.django import DjangoEventSourcingAdapter
from support import files, needs_pg, run_driver, store_env, write
from support_d import start_worker, stop, until

pytestmark = needs_pg

WRITES = r'''
import json, random
from django.core.management import call_command
call_command("boot")
from shared.runtime import get_app
app = get_app()
rnd = random.Random(11)
names = ["Müller Metallbau", "Maschinenbau Ölpe", "Zerspanung Kunz", "Fräserei Groß", "Holz 2 KG", "Mueller & Söhne"]
ids = [app.run_list_company(f"s{i}", f"{rnd.choice(names)} {i}", rnd.choice(["Olda", "Siegal"]),
                            rnd.choice(["Olda", "Siegal-Wittgenbrink", "Märkhofener Land"]),
                            rnd.sample(["25", "28", "29"], rnd.randint(1, 2)), ["Metallbearbeitung"],
                            "Präzision aus Südwestheide", 50.8 + rnd.random() / 5, 7.8 + rnd.random() / 3,
                            f"2021-0{rnd.randint(1, 9)}-1{rnd.randint(0, 9)}") for i in range(160)]
for company in ids[:20]:  # a rename rewrites the words of a row that has them
    app.run_rename_company(company, "Okapiwerk Fräsen")
print(json.dumps(len(ids)))
'''

READS = r'''
import json
from listing import finders, projections
from shared import mongo, query

coll = mongo.get_db()[projections.COMPANIES_COLLECTION]
store = mongo.Rows(coll, finders._INTERNAL)
probed = store.vocabulary()[0]
distinct = {w for row in coll.find({}, {mongo.WORDS: 1}) for w in row.get(mongo.WORDS, [])}
every = list(coll.find({}, finders._INTERNAL))
spec = finders.SPEC_FIND_COMPANIES
cases = []
for params in ({"q": ["metallbau"]}, {"q": ["muller"]}, {"q": ["maschinenbou"]}, {"q": ["fraes"]}, {"q": ["okapiwerk"]},
               {"sort": ["distance"], "near": ["50.9,-12.1"], "pageSize": ["9"]},
               {"sort": ["name"], "districts": ["Olda"], "page": ["2"]}, {"branch": ["25"]}, {}):
    cases.append({"params": params, "same": finders.find_companies(params) == query.run(spec, every, params)})
print(json.dumps({"same_vocabulary": probed == distinct, "words": len(distinct), "rows": len(every), "cases": cases}))
'''


@pytest.fixture(scope="module")
def result(tmp_path_factory) -> dict:
    pymongo = pytest.importorskip("pymongo")
    out = tmp_path_factory.mktemp("search")
    app = write(out, files(DjangoEventSourcingAdapter, "search"))
    env = store_env(DjangoEventSourcingAdapter)
    done = run_driver(app, WRITES, {**env, "APP_ROLE": "api"})
    assert done.returncode == 0, done.stderr[-3000:]
    db = pymongo.MongoClient(env["MONGO_URL"])[env["MONGO_DB"]]
    rows = db["rm_companies"]

    def settled() -> bool:
        # a row lands before its words reach the vocabulary, inside the same handler step
        stored = {w for row in rows.find({}, {"_words": 1}) for w in row.get("_words", [])}
        return stored == {d["_id"] for d in db["rm_companies_vocabulary"].find({"_id": {"$type": "string"}})}

    log = out / "worker.log"
    worker = start_worker(app, env, log)
    try:
        folded = until(lambda: rows.count_documents({}) == 160 and rows.count_documents({"name": "Okapiwerk Fräsen"}) == 20
                       and settled())
    finally:
        stop(worker)
    assert folded, log.read_text()[-3000:]
    done = run_driver(app, READS, {**env, "APP_ROLE": "api"})
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_store_vocabulary_is_the_distinct_stored_words(result):
    # catches a vocabulary read that skips or repeats words
    assert result["rows"] == 160 and result["words"] > 10
    assert result["same_vocabulary"]


def test_every_store_answer_equals_the_runtime_answer(result):
    # catches the slim load or the word narrowing changing an answer
    for case in result["cases"]:
        assert case["same"], case
