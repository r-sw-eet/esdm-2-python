"""0009 search narrowed inside the store, on both targets: the finder hands the runtime only the
rows that can match, and the answer stays the one a full scan gives. Each test names the wrong
implementation it catches."""

from __future__ import annotations

import types
from pathlib import Path

import pytest

from esdm2python.adapters.django.adapter import DjangoEventSourcingAdapter
from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from esdm2python.model import create_model, load_directory
from support_d import mongo_module

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
ADAPTERS = [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter]


def _files(adapter, name: str) -> dict[str, str]:
    return adapter().generate(create_model(load_directory(EXAMPLES / name / "model"))).files()


def _runtime(files: dict[str, str]):
    runtime = types.ModuleType("query_runtime")
    exec(compile(files["shared/query.py"], "shared/query.py", "exec"), runtime.__dict__)
    return runtime


def _specs(files: dict[str, str], finders: str) -> dict:
    source = "\n".join(line for line in files[finders].splitlines() if not line.startswith(("from ", "import ")))
    scope: dict = {}
    exec(compile(source, finders, "exec"), scope)
    return {k: v for k, v in scope.items() if k.startswith("SPEC_")}


def _q(**params) -> dict[str, list[str]]:
    return {k: v if isinstance(v, list) else [str(v)] for k, v in params.items()}


class CountingStore:
    """The store contract both targets implement, over a list, counting the rows it hands out."""

    def __init__(self, runtime, search: dict | None, rows: list[dict]) -> None:
        self.docs = rows
        self.stored = {id(r): runtime.stored_words(search, r) if search else ([], []) for r in rows}
        self.fetched = 0

    def vocabulary(self):
        words, branch = set(), set()
        for found, branch_words in self.stored.values():
            words |= set(found)
            branch |= set(branch_words)
        return words, branch

    def find(self, words, filters):
        def admits(row) -> bool:
            stored = set(self.stored[id(row)][0])
            if any(not stored & set(group) for group in words or []):
                return False
            for op, field, value in filters:
                if (row.get(field) not in value) if op == "in" else (row.get(field) != value):
                    return False
            return True

        out = [r for r in self.docs if admits(r)]
        self.fetched += len(out)
        return out


FILLER = ["Haus", "Garten", "Meer", "Stadt", "Wald", "Fluss", "Berg", "Nacht", "Sommer", "Winter"]


def _catalog() -> list[dict]:
    rows = []
    for i in range(5000):
        title = (
            "Die Zauberflöte im Moor" if i == 1234
            else "Zauberflöten für Kinder" if i == 4321
            else f"{FILLER[i % 10]} {FILLER[(i * 7) % 10]} Nummer {i}"
        )
        rows.append({
            "id": f"c-{i:04d}", "titleId": f"t-{i}", "title": title, "authors": f"Autor {FILLER[i % 7]}",
            "subjects": ["Oper"] if i in (1234, 4321) else [FILLER[i % 3]], "genre": ["Roman", "Krimi"][i % 2],
            "branch": f"B{i % 3}", "lat": 51.9, "lng": -12.4, "shelfMark": "X",
            "status": ["available", "on-loan"][i % 2],
        })
    return rows


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_search_fetches_only_candidates_and_answers_like_a_full_scan(adapter):
    # catches find({}) / objects.all() in front of the scorer: 5000 rows, 2 matches, at most 8 fetched
    files = _files(adapter, "library")
    runtime = _runtime(files)
    spec = _specs(files, "circulation/finders.py")["SPEC_SEARCH_CATALOG"]
    rows = _catalog()
    cases = [("Zauberflöte", {}), ("zauberflote", {"branches": ["B1"]}), ("zauberf", {"sort": "title,branch"}),
             ("Zauberflöhte", {}), ("zauberflöte moor", {"genres": ["Roman"], "status": "on-loan"}), ("oper", {})]
    for q, extra in cases:
        query = _q(q=q, **extra)
        store = CountingStore(runtime, spec["search"], rows)
        assert runtime.run_store(spec, store, query) == runtime.run(spec, rows, query), (q, extra)
        assert store.fetched <= 8, f"{q} {extra}: fetched {store.fetched} of 5000 rows"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_search_with_an_unknown_word_fetches_nothing(adapter):
    # catches a store asked for rows although one query word matches no stored word
    files = _files(adapter, "library")
    runtime = _runtime(files)
    spec = _specs(files, "circulation/finders.py")["SPEC_SEARCH_CATALOG"]
    rows = _catalog()
    store = CountingStore(runtime, spec["search"], rows)
    query = _q(q="quantenphysik zauberflöte")
    assert runtime.run_store(spec, store, query) == runtime.run(spec, rows, query)
    assert store.fetched == 0


def test_branch_prefixes_and_stemming_answer_like_a_full_scan():
    # catches a prefix cut decided on the candidates' words instead of every stored word
    from tests.test_query_parameters import SEARCH_ROWS

    files = _files(DjangoEventSourcingAdapter, "search")
    runtime = _runtime(files)
    specs = _specs(files, "listing/finders.py")
    assert specs["SPEC_FIND_COMPANIES_TUNED"]["search"]["branches"]
    for spec in (specs["SPEC_FIND_COMPANIES"], specs["SPEC_FIND_COMPANIES_TUNED"]):
        for q in ["fraesen", "frasen", "gies", "Werkzueg", "werkzeug", "verwerkzeug", "zerspanung", "dron", "!!"]:
            for extra in [{}, {"districts": ["ML"]}]:
                query = _q(q=q, **extra)
                store = CountingStore(runtime, spec["search"], SEARCH_ROWS)
                assert runtime.run_store(spec, store, query) == runtime.run(spec, SEARCH_ROWS, query), (q, extra)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_one_row_query_looks_its_key_up_in_the_store(adapter):
    # catches a one-row query that loads every row to keep one
    files = _files(adapter, "todo")
    runtime = _runtime(files)
    spec = _specs(files, "tasks/finders.py")["SPEC_GET_TASK"]
    assert spec["lookup_store"] is True
    rows = [{"id": f"t{n:04d}", "title": f"task {n}", "completed": False} for n in range(5000)]
    store = CountingStore(runtime, None, rows)
    assert runtime.run_store(spec, store, _q(id="t0007")) == (200, {"items": [rows[7]], "total": 1})
    assert store.fetched == 1
    counting = CountingStore(runtime, None, rows)
    runtime.run_store(spec, counting, _q(id="nobody"))
    assert counting.fetched == 0


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_plain_equality_constraints_narrow_in_the_store(adapter):
    # catches a list query that loads every row although its constraint is a plain field match
    files = _files(adapter, "library")
    runtime = _runtime(files)
    spec = _specs(files, "circulation/finders.py")["SPEC_LIST_LOANS"]
    rows = [{"id": f"l{n}", "copyId": f"c{n % 100}", "readerId": f"r{n % 50}", "title": "x", "dueAt": f"2026-01-{n % 28 + 1:02d}",
             "heldFor": "", "returnedOn": "", "status": "open"} for n in range(5000)]
    store = CountingStore(runtime, None, rows)
    query = _q(readerId="r7", copyId="c7")
    assert runtime.run_store(spec, store, query) == runtime.run(spec, rows, query)
    assert store.fetched == 50  # the rows of reader r7 with copy c7, not 5000


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_finders_never_load_the_whole_read_model(adapter):
    # catches the emitted finders going back to find({}) before the runtime, or a searched read
    # model whose rows keep no indexed words
    files = _files(adapter, "library")
    finders = files["circulation/finders.py"]
    assert "find({}" not in finders
    assert "return run_store(SPEC_SEARCH_CATALOG, rows, query)" in finders
    projections = files["circulation/projections.py"]
    assert "(WORDS, {})" in projections  # the multikey index of the words
    assert 'index_words(rows, "id", data.get("id"), CATALOG_SEARCH)' in projections


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_inserting_fold_indexes_the_row_in_hand(adapter):
    # catches a fold that writes a row, reads it back and writes its words: three round trips
    # per event, so the read side fell behind the writes
    projections = _files(adapter, "library")["circulation/projections.py"]
    created = projections[projections.index("if event.type == domain.COPY_ADDED"):projections.index("elif event.type == domain.COPY_CHECKED_OUT")]
    assert 'row.update(words_of(CATALOG_SEARCH, {"id": data.get("id"), **row}))' in created
    assert 'upsert(rows, {"id": data.get("id")}, row, position)' in created
    assert "index_words" not in created
    key = projections[projections.index("def key_catalog"):]
    assert "return keyed.SKIP" in key  # an event the read model ignores takes no thread


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_api_creates_the_indexes_before_it_serves(adapter):
    # catches indexes created only by the worker, so the api searches unindexed words
    files = _files(adapter, "library")
    api = files["start.sh"].split("api)")[1].split(";;")[0]
    assert api.index("manage.py boot") < api.index("exec sh serve.sh")
    assert "app.at_boot(circulation_projections.prepare)" in files["shared/management/commands/boot.py"]


def test_mongo_vocabulary_skips_rows_not_indexed_yet():
    # catches the null a multikey index scan answers for a row upserted before its words were set
    mongo = mongo_module(_files(DjangoEventSourcingDbAdapter, "library"))

    class Collection:
        def distinct(self, field):
            return [None, "oper"] if field == "_words" else [None]

    rows = mongo["Rows"](Collection(), {}, branches=True)
    assert (rows.distinct("_words"), rows.distinct("_branch")) == ({"oper"}, set())


def test_the_fast_word_paths_cut_and_spell_as_the_character_walk_did():
    # catches an ASCII shortcut or translate table that cuts or spells a text differently
    import random
    import unicodedata

    from esdm2python.runtime import query

    def walk_cut(text):
        out, current = [], []
        for c in text:
            if unicodedata.category(c).startswith("L") or unicodedata.category(c) == "Nd":
                current.append(c)
            elif current:
                out.append("".join(current))
                current = []
        return out + (["".join(current)] if current else [])

    def walk_strip(text):
        return "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")

    rng = random.Random(7)
    alphabet = "abcXYZ09 _-.,&/()²½Ⅻ\täöüßÄéçñØ漢٣"
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 16)))
        assert query._cut(text) == walk_cut(text), text
        assert query._strip_marks(text) == walk_strip(text), text
        for table, spelling in ((query._FIRST, query._FIRST_SPELLING), (query._SECOND, query._SECOND_SPELLING)):
            assert query._spell(text, spelling) == "".join(table.get(c, c) for c in text), text
