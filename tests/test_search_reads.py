"""Searched read models that answer fast: a list without a query text computes no row's words,
a list that reads every row (facets, a distance) loads only the fields its answer reads, and a
text's words and sort copy are folded once per process. Measured before: a nearest or browse
query over 5,000 companies took 1.1 s, almost all of it re-cutting every row's words."""

from __future__ import annotations

import random

from esdm2python.adapters.django.adapter import DjangoEventSourcingAdapter

from test_read_perf import _files, _q, _runtime, _specs


def _rows(n: int) -> list[dict]:
    rnd = random.Random(3)
    names = ["Müller Metallbau", "Maschinenbau Ölpe", "Zerspanung Kunz", "Fräserei Groß", "Holz 2 KG"]
    return [
        {
            "id": f"c{i:05d}", "slug": f"s{i}", "name": f"{rnd.choice(names)} {i}", "city": rnd.choice(["Olda", "Siegal"]),
            "district": rnd.choice(["Olda", "Siegal-Wittgenbrink", "Märkhofener Land"]),
            "branchCodes": rnd.sample(["25", "28", "29"], rnd.randint(1, 2)),
            "branchTitles": ["Metallbearbeitung"], "description": "Präzision aus Südwestheide, seit 1990 " * 3,
            "lat": 50.8 + rnd.random() / 5, "lng": -12.2 + rnd.random() / 3, "listedOn": f"2021-0{rnd.randint(1, 9)}-1{rnd.randint(0, 9)}",
        }
        for i in range(n)
    ]


class Store:
    """The store contract with a word index over `rows`; records what each call loaded."""

    slim = True

    def __init__(self, runtime, spec: dict, rows: list[dict]) -> None:
        self.rows_ = rows
        self.spec = spec
        self.words = {r["id"]: set(runtime.stored_words(spec["search"], r)[0]) for r in rows}
        self.calls: list[tuple] = []

    def vocabulary(self):
        return set().union(*self.words.values()), set()

    def find(self, words, filters, fields=None):
        self.calls.append((words, filters, fields))
        found = [r for r in self.rows_ if all(self.words[r["id"]] & set(g) for g in words or [])]
        for op, field, value in filters:
            if op == "in":
                found = [r for r in found if r.get(field) in value]
            elif op == "has":
                found = [r for r in found if value in (r.get(field) or [])]
        return [{k: v for k, v in r.items() if fields is None or k in fields} for r in found]


def _setup():
    files = _files(DjangoEventSourcingAdapter, "search")
    runtime = _runtime(files)
    spec = _specs(files, "listing/finders.py")["SPEC_FIND_COMPANIES"]
    return runtime, spec


def test_a_list_without_a_query_text_cuts_no_rows_words():
    # catches the searcher indexing every loaded row although no word is matched: 1.1 s per page
    runtime, spec = _setup()
    rows = _rows(500)
    cut = 0
    original = runtime._words_with_second

    def counted(text):
        nonlocal cut
        cut += 1
        return original(text)

    runtime._words_with_second = counted
    runtime.answer(spec, rows, runtime.parse_params(spec, _q(sort="distance", near="50.9,-12.1")))
    runtime.answer(spec, rows, runtime.parse_params(spec, _q(sort="name", districts=["Olda"])))
    assert cut == 0


def test_a_text_is_folded_once_per_process():
    # catches words and sort copies recomputed on every query for the same stored text
    runtime, spec = _setup()
    rows = _rows(200)
    runtime._words_with_second.memo.clear()
    runtime.sort_copy.memo.clear()
    copies, memoized = [0], runtime.sort_copy

    def counted(text):
        copies[0] += 1
        return memoized(text)

    runtime.sort_copy = counted
    try:
        for _ in range(3):
            runtime.answer(spec, rows, runtime.parse_params(spec, _q(q="metallbau", sort="name")))
    finally:
        runtime.sort_copy = memoized
    # every memo entry is one fold: no stored text folded twice, and sort copies answered from the memo
    texts = {t for r in rows for t in (r["name"], r["city"], r["description"], "Metallbearbeitung")}
    assert len(runtime._words_with_second.memo) <= len(texts) + 2
    assert copies[0] > len(memoized.memo) > 0


def test_a_full_memo_is_cleared_whole_at_its_limit():
    # catches a memo that grows without bound, or one that evicts entry by entry
    runtime, _ = _setup()
    assert (runtime.FOLDED_LIMIT, runtime.FACTOR_LIMIT) == (50_000, 200_000)
    calls = []
    small = runtime._memo(3)(lambda x: calls.append(x) or x * 2)
    assert [small(i) for i in (1, 2, 3, 1)] == [2, 4, 6, 2] and calls == [1, 2, 3]
    assert small(4) == 8 and len(small.memo) == 1  # full at 3: cleared, then 4 kept
    assert small(1) == 2 and calls == [1, 2, 3, 4, 1]


def test_a_full_table_answer_loads_only_the_fields_it_reads_then_the_page():
    # catches a nearest or facet query that loads every column of every row (descriptions too)
    runtime, spec = _setup()
    rows = _rows(300)
    for params in (_q(sort="distance", near="50.9,-12.1", pageSize=7), _q(sort="name", districts=["Olda"], page=2),
                   _q(branch="25", sort="-listedOn"), _q()):
        store = Store(runtime, spec, rows)
        status, body = runtime.run_store(spec, store, params)
        assert (status, body) == runtime.run(spec, rows, params), params
        whole, page = store.calls
        assert "description" not in whole[2] and "slug" not in whole[2]
        assert page[2] is None and page[1][0][0] == "in"
        assert len(page[1][0][2]) == len(body["items"])


def test_a_searched_answer_equals_the_runtime_answer():
    # catches a store path that drops rows the runtime would match (typos, prefixes, second spelling)
    runtime, spec = _setup()
    rows = _rows(300)
    for q in ("metallbau", "muller", "mueller metal", "maschinenbou", "fraeserei 12", "xylophon"):
        params = _q(q=q, pageSize=50)
        assert runtime.run_store(spec, Store(runtime, spec, rows), params) == runtime.run(spec, rows, params), q
