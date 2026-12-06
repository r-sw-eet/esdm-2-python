"""Reads that stay fast as the read model grows: the runtime folds each row's sort copy once, and
the MongoDB read store sorts, counts and pages a plain list itself instead of handing every row
to the runtime. Each test names the wrong implementation it catches."""

from __future__ import annotations

import random
import types
from pathlib import Path

import pytest

from esdm2python.adapters.django.adapter import DjangoEventSourcingAdapter
from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from esdm2python.model import create_model, load_directory
from support_d import mongo_module

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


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


def _companies(n: int, seed: int = 7) -> list[dict]:
    rnd = random.Random(seed)
    names = ["Müller 2 GmbH", "Muller 10 KG", "müller 2 gmbh", "Öl AG", "Oel AG", "Zeta", "a"]
    return [
        {
            "id": f"{rnd.randint(1, n * 4):x}",
            "slug": f"s{i}",
            "name": rnd.choice(names) + ("" if rnd.random() < 0.3 else f" {rnd.randint(1, 30)}"),
            "district": rnd.choice(["Olda", "Siegal", "Habel"]),
            "branchCodes": rnd.sample(["25", "28", "29", "46"], rnd.randint(1, 2)),
            "listedOn": f"2020-0{rnd.randint(1, 9)}-1{rnd.randint(0, 9)}",
        }
        for i in range(n)
    ]


@pytest.mark.parametrize("adapter", [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter])
def test_the_runtime_folds_each_rows_sort_copy_once(adapter):
    # catches a comparator that rebuilds both rows' sort copies on every comparison: n log n
    # German folds, 4.7 s for one directory page over 5,000 rows
    files = _files(adapter, "directory")
    runtime = _runtime(files)
    spec = _specs(files, "listing/finders.py")["SPEC_FIND_COMPANIES"]
    rows = _companies(2000)
    calls = 0
    fold = runtime.sort_copy

    def counted(text):
        nonlocal calls
        calls += 1
        return fold(text)

    runtime.sort_copy = counted
    runtime.answer(spec, rows, runtime.parse_params(spec, _q(sort="name")))
    assert calls == 2 * len(rows)  # the name and the key, once per row


def test_the_runtime_order_is_unchanged():
    # the stable passes must give the old comparator's order: the sort copy, then the bytes,
    # descending parts turned around, the key last
    runtime = _runtime(_files(DjangoEventSourcingAdapter, "directory"))
    spec = {
        "name": "f", "list": True, "key": "id", "required": [], "lookup": None, "constraints": [],
        "params": {
            "sort": {"type": "string", "enum": ["name", "-listedOn", "-name,listedOn"], "default": "name"},
            "page": {"type": "integer", "default": 1, "minimum": 1},
            "pageSize": {"type": "integer", "default": 50, "minimum": 1, "maximum": 5000},
        },
        "fields": {"id": "text", "listedOn": "bytes", "name": "text"}, "search": None, "facets": [], "geo": None,
    }
    rows = _companies(600)
    for row in rows[::7]:
        row["listedOn"] = None

    def expected(sort: str) -> list[str]:
        def component(kind, value):
            if value is None:
                return (0,)
            if kind == "text":
                return (1, runtime.sort_copy(str(value)).encode(), str(value).encode())
            return (1, str(value).encode())

        out = list(rows)
        out.sort(key=lambda r: component("text", r["id"]))
        for part in reversed(sort.split(",")):
            name = part.lstrip("-")
            out.sort(key=lambda r: component(spec["fields"][name], r[name]), reverse=part.startswith("-"))
        return [r["slug"] for r in out]

    for sort in ("name", "-listedOn", "-name,listedOn"):
        got = runtime.answer(spec, rows, runtime.parse_params(spec, _q(sort=sort, pageSize=600)))
        assert [r["slug"] for r in got["items"]] == expected(sort), sort


class PagingStore:
    """A store with `page`: records what the runtime asked it for."""

    def __init__(self) -> None:
        self.paged: list[tuple] = []
        self.loaded = 0

    def vocabulary(self):
        return set(), set()

    def find(self, words, filters):
        self.loaded += 1
        return []

    def page(self, filters, order, offset, limit):
        self.paged.append((filters, order, offset, limit))
        return [{"id": "x"}], 123


def test_a_plain_list_is_paged_by_the_store():
    # catches a finder that loads every matching row into the API to sort and cut one page
    files = _files(DjangoEventSourcingAdapter, "directory")
    runtime = _runtime(files)
    spec = _specs(files, "listing/finders.py")["SPEC_FIND_COMPANIES"]
    store = PagingStore()
    status, body = runtime.run_store(spec, store, _q(districts=["Olda"], branch="25", sort="-listedOn", page=3, pageSize=20))
    assert (status, body) == (200, {"items": [{"id": "x"}], "total": 123})
    assert store.loaded == 0
    filters, order, offset, limit = store.paged[0]
    assert filters == [("in", "district", ["Olda"]), ("has", "branchCodes", "25")]
    assert order == [("listedOn", True, "bytes"), ("id", False, "text")]
    assert (offset, limit) == (40, 20)


def test_the_runtime_keeps_what_the_store_cannot_page():
    # a search, facets or a store that refuses the order still go through the runtime
    files = _files(DjangoEventSourcingAdapter, "search")
    runtime = _runtime(files)
    searched = {n: s for n, s in _specs(files, "listing/finders.py").items() if s.get("search")}
    assert searched
    for name, spec in searched.items():
        store = PagingStore()
        runtime.run_store(spec, store, _q(q="metall"))
        assert not store.paged, name

    class Refusing(PagingStore):
        def page(self, *args):
            return None

    files = _files(DjangoEventSourcingAdapter, "directory")
    runtime = _runtime(files)
    spec = _specs(files, "listing/finders.py")["SPEC_FIND_COMPANIES"]
    store = Refusing()
    runtime.run_store(spec, store, _q())
    assert store.loaded == 1


@pytest.mark.parametrize("adapter", [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter])
def test_the_read_model_keeps_a_sort_copy_the_finder_pages_by(adapter):
    # catches a store order without the German sort copy (byte order would put "Öl" after "Zeta")
    files = _files(adapter, "directory")
    finders, projections = (files[f"listing/{m}.py"] for m in ("finders", "projections"))
    assert '"name": ("_sort_name", "name")' in finders and '"listedOn": ("listedOn",)' in finders
    assert '"_sort_name": 0' in finders  # the copy never leaves the store
    assert '[("_sort_name", 1), ("name", 1), ("_sort_id", 1), ("id", 1)]' in projections  # the page sort, tie-break included
    assert projections.count('"_sort_name": sort_value(data.get("name", ""))') == 2  # a rename moves the row


def test_a_page_past_the_end_sends_no_offset():
    # catches page=99999999999999999999 sent as skip(): past a 64-bit int the store answers 500
    mongo = mongo_module(_files(DjangoEventSourcingAdapter, "directory"))
    sent: list = []

    class Collection:
        def aggregate(self, pipeline):
            sent.append(pipeline)
            return iter([{"rows": [], "total": [{"n": 3}]}])

    def ints(value):
        if isinstance(value, dict):
            return [n for v in value.values() for n in ints(v)]
        if isinstance(value, list):
            return [n for v in value for n in ints(v)]
        return [value] if isinstance(value, int) and not isinstance(value, bool) else []

    rows = mongo["Rows"](Collection(), {}, order={"id": ("_sort_id", "id")})
    assert rows.page([], [("id", False, "text")], 10**20, 15) == ([], 3)
    assert sent and all(abs(n) < 2**63 for n in ints(sent)), sent
