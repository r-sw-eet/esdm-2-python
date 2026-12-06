"""The vocabulary of a search index on a real MongoDB (blueprint 1001 M14, nimbus
vocabularyIntegration_test): the words the rows hold live in `<collection>_vocabulary`, one
document per word beside a version document, and a search reads them through a copy kept until
the version moves. The rows of 40 companies are written side by side, each company's events in
order, while searches run; a deleted row gives its words up; a vocabulary left wrong is made equal
to the rows at start. Needs ESDM2PYTHON_TEST_MONGO.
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
import random
import threading
from listing import domain, finders, projections
from shared import mongo

db = mongo.get_db()
db.client.drop_database(db.name)
projections.prepare()

lock = threading.Lock()
counter = [0]


def apply(kind, payload):
    with lock:
        counter[0] += 1
        position = counter[0]
    ev = event(position, kind, payload, subject="/company/" + payload["id"])
    projections.project_companies(ev)
    projections.project_companies_tuned(ev)


def listed(id_, name, titles):
    apply(domain.LISTED, {"id": id_, "slug": id_, "name": name, "city": "Olda", "district": "OQ", "branchCodes": ["25"],
                          "branchTitles": titles, "description": "Lohnfertigung", "lat": 51.0, "lng": -13.0,
                          "listedOn": "2026-01-01"})


def ask(q):
    status, answer = finders.find_companies_tuned({"q": [q]})
    assert status == 200, answer
    return {"ids": [item["id"] for item in answer["items"]], "total": answer["total"], "hits": answer.get("hits")}


def vocabulary(rows):
    return sorted(str(d["_id"]) for d in db[rows + "_vocabulary"].find({"_id": {"$type": "string"}}))


def stored(rows):
    return sorted({w for d in db[rows].find({}) for w in d.get("_words") or []})


def equal(rows):
    return vocabulary(rows) == stored(rows)


listed("a", "Verpackung Meyer", ["Packung und Lager"])
listed("b", "Verpackung Schulte", ["Spedition"])
whole = ask("verpackung")
apply(domain.RENAMED, {"id": "a", "name": "Meyer Logistik"})
one_left = ask("verpackung")
apply(domain.RENAMED, {"id": "b", "name": "Schulte Transporte"})
none_left = ask("verpackung")
apply(domain.RENAMED, {"id": "b", "name": "Verpackung Schulte"})
back = ask("verpackung")

rnd = random.Random(42)


def distance(a, b):
    row = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        nxt = [i]
        for j in range(1, len(b) + 1):
            nxt.append(min(row[j] + 1, nxt[j - 1] + 1, row[j - 1] + (a[i - 1] != b[j - 1])))
        row = nxt
    return row[len(b)]


# words no typo or prefix rule links, or the answers expected below are not exact
BARE = []
while len(BARE) < 60:
    word = "".join(rnd.choice("bdfgklmnprtz") + rnd.choice("aiou") for _ in range(3)) + rnd.choice("bdfgklmnprtz") + "a"
    if all(distance(word, other) > 2 for other in BARE):
        BARE.append(word)
POOL = ["ver" + word for word in BARE]
tuned = projections.COMPANIES_TUNED_SEARCH
apart = all(mongo.words_of(tuned, {"name": w})["_words"] == [w] and mongo.words_of(tuned, {"name": b})["_words"] == [b]
            for w, b in zip(POOL, BARE))
plans = [{"id": f"k{i}", "names": [rnd.choice(POOL) for _ in range(12)]} for i in range(40)]

searching = [True]
asked = [0]


def searches():
    while searching[0]:
        ask(POOL[asked[0] % len(POOL)])
        asked[0] += 1


def run(plan):
    listed(plan["id"], plan["names"][0], BARE)
    for name in plan["names"][1:]:
        apply(domain.RENAMED, {"id": plan["id"], "name": name})


searcher = threading.Thread(target=searches)
searcher.start()
writers = [threading.Thread(target=run, args=(plan,)) for plan in plans]
for t in writers:
    t.start()
for t in writers:
    t.join()
searching[0] = False
searcher.join()
after_churn = {"plain": equal(projections.COMPANIES_COLLECTION), "tuned": equal(projections.COMPANIES_TUNED_COLLECTION)}
final_names = [plan["names"][-1] for plan in plans]
wrong = cut = 0
for word in POOL:
    holders = final_names.count(word)
    if holders == 0:
        cut += 1
    if ask(word)["total"] != (holders if holders else len(plans)):
        wrong += 1
version = (db[projections.COMPANIES_TUNED_COLLECTION + "_vocabulary"].find_one({"_id": 0}) or {}).get("version", 0)

# a search with no change in between reads the version only, never the words again
reads = {"words": 0}
words_coll = db[projections.COMPANIES_TUNED_COLLECTION + "_vocabulary"]
real_find = type(words_coll).find


def counting_find(self, *args, **kwargs):
    if self.name.endswith("_vocabulary") and args and args[0] == {"_id": {"$type": "string"}}:
        reads["words"] += 1
    return real_find(self, *args, **kwargs)


type(words_coll).find = counting_find
ask(POOL[0])
ask(POOL[1])
type(words_coll).find = real_find

# a vocabulary left wrong by an older version or a crash is made equal to the rows at start
words_coll.insert_one({"_id": "longgone"})
words_coll.delete_one({"_id": BARE[0]})
projections.prepare()
after_start = equal(projections.COMPANIES_TUNED_COLLECTION)

print(json.dumps({"whole": whole, "one_left": one_left, "none_left": none_left, "back": back, "apart": apart,
                  "after_churn": after_churn, "wrong": wrong, "cut": cut, "asked": asked[0], "version": version,
                  "word_reads": reads["words"], "after_start": after_start}))
db.client.drop_database(db.name)
'''

DELETE_DRIVER = EVENT + r'''
import json
from circulation import domain, projections
from shared import mongo

db = mongo.get_db()
db.client.drop_database(db.name)
projections.prepare()
rows = projections.CATALOG_COLLECTION


def vocabulary():
    return sorted(str(d["_id"]) for d in db[rows + "_vocabulary"].find({"_id": {"$type": "string"}}))


def copy(position, id_, title):
    projections.project_catalog(event(position, domain.COPY_ADDED, {
        "id": id_, "titleId": "t", "title": title, "authors": "Fontane", "subjects": [], "genre": "roman",
        "branch": "mitte", "lat": 0.0, "lng": 0.0, "shelfMark": "x", "status": "available"}))


copy(1, "c1", "Effi Briest")
copy(2, "c2", "Der Stechlin")
both = vocabulary()
projections.project_catalog(event(3, domain.COPY_WITHDRAWN, {"id": "c1"}))
left = vocabulary()
# an older event handled again after a restart lands nowhere, so its words stay out
copy(5, "c3", "Irrungen Wirrungen")
copy(4, "c3", "Frau Jenny Treibel")
replayed = vocabulary()
stored = sorted({w for d in db[rows].find({}) for w in d.get("_words") or []})
print(json.dumps({"both": both, "left": left, "replayed": replayed, "stored": stored}))
db.client.drop_database(db.name)
'''


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_vocabulary_follows_renames_races_and_a_restart(tmp_path, adapter):
    pytest.importorskip("pymongo")
    app = write(tmp_path, files(adapter, "search"))
    done = run_driver(app, DRIVER, {"MONGO_URL": MONGO, "MONGO_DB": "vocab_" + uuid.uuid4().hex[:8]}, timeout=300)
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out["whole"]["ids"] == ["a", "b"], out
    assert out["one_left"] == {"ids": ["b"], "total": 1, "hits": [{"matchedIn": ["name"]}]}, out
    assert out["none_left"] == {"ids": ["a"], "total": 1, "hits": [{"matchedIn": ["branchTitles"]}]}, out
    assert out["back"]["ids"] == ["b"], out
    assert out["apart"] is True, "the words of the run are not apart"
    assert out["after_churn"] == {"plain": True, "tuned": True}, "a vocabulary differs from its rows: " + json.dumps(out)
    assert out["wrong"] == 0, "a search read an outdated vocabulary: " + json.dumps(out)
    assert out["asked"] > 0 and out["version"] > 0 and out["cut"] > 0, out
    assert out["word_reads"] == 0, "a search with an unchanged version read the words again: " + json.dumps(out)
    assert out["after_start"] is True, out


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_deleted_row_gives_its_words_up(tmp_path, adapter):
    pytest.importorskip("pymongo")
    app = write(tmp_path, files(adapter, "library"))
    done = run_driver(app, DELETE_DRIVER, {"MONGO_URL": MONGO, "MONGO_DB": "vocab_" + uuid.uuid4().hex[:8]}, timeout=300)
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert "effi" in out["both"] and "stechlin" in out["both"], out
    assert "effi" not in out["left"] and "stechlin" in out["left"], out
    assert "jenny" not in out["replayed"] and "irrungen" in out["replayed"], out
    assert out["replayed"] == out["stored"], out


SILENT_DRIVER = EVENT + r'''
import json
from circulation import domain, projections
from shared import mongo

db = mongo.get_db()
db.client.drop_database(db.name)
projections.prepare()
rows = projections.CATALOG_COLLECTION


def copy(position, id_, title):
    projections.project_catalog(event(position, domain.COPY_ADDED, {
        "id": id_, "titleId": "t", "title": title, "authors": "Fontane", "subjects": [], "genre": "roman",
        "branch": "mitte", "lat": 0.0, "lng": 0.0, "shelfMark": "x", "status": "available"}))


copy(5, "c3", "Irrungen Wirrungen")
projections.upsert = lambda *args, **kwargs: None  # a guard that refuses without saying so
copy(4, "c3", "Frau Jenny Treibel")
vocabulary = sorted(str(d["_id"]) for d in db[rows + "_vocabulary"].find({"_id": {"$type": "string"}}))
stored = sorted({w for d in db[rows].find({}) for w in d.get("_words") or []})
print(json.dumps({"vocabulary": vocabulary, "stored": stored}))
db.client.drop_database(db.name)
'''


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_vocabulary_takes_the_words_the_row_holds_after_the_write(tmp_path, adapter):
    # catches words taken from the event (nimbus fix A): a write refused without a False answer added them
    pytest.importorskip("pymongo")
    app = write(tmp_path, files(adapter, "library"))
    done = run_driver(app, SILENT_DRIVER, {"MONGO_URL": MONGO, "MONGO_DB": "vocab_" + uuid.uuid4().hex[:8]}, timeout=300)
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert "jenny" not in out["vocabulary"] and out["vocabulary"] == out["stored"], out
