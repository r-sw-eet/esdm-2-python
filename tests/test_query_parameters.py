"""Proposals 0008 and 0009 on both targets: the emitted finder specs run through the emitted
runtime (`shared/query.py`) against the directory and search example data. Each test names
the wrong implementation it catches."""

from __future__ import annotations

import types
from pathlib import Path

import pytest

from esdm2python import queries as q0008
from esdm2python.adapters.django.adapter import DjangoEventSourcingAdapter
from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from esdm2python.model import create_model, load_directory

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
ADAPTERS = [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter]


def _model(name: str):
    return create_model(load_directory(EXAMPLES / name / "model"))


def _specs(files: dict[str, str]) -> dict:
    """The SPEC_* dicts of the emitted finders, evaluated against the emitted runtime."""
    runtime = types.ModuleType("query_runtime")
    exec(compile(files["shared/query.py"], "shared/query.py", "exec"), runtime.__dict__)
    source = "\n".join(
        line for line in files["listing/finders.py"].splitlines()
        if not line.startswith(("from listing.", "from shared.", "from shared ", "import "))
    )
    scope: dict = {"run": runtime.run}
    exec(compile(source, "finders.py", "exec"), scope)
    return {k: v for k, v in scope.items() if k.startswith("SPEC_")}, runtime


def _q(**params) -> dict[str, list[str]]:
    return {k: v if isinstance(v, list) else [str(v)] for k, v in params.items()}


ROWS = [
    {"id": "a", "slug": "acme", "name": "Acme Fräsen", "district": "ML", "branchCodes": ["28.41"], "listedOn": "2026-03-01"},
    {"id": "e", "slug": "oehler", "name": "Öhler Stahl", "district": "SP", "branchCodes": ["24.10"], "listedOn": "2026-02-14"},
    {"id": "z", "slug": "zimmer", "name": "Zimmer Guss", "district": "SP", "branchCodes": ["24.52"], "listedOn": "2026-07-05"},
    {"id": "b", "slug": "baco", "name": "baco Metall", "district": "ML", "branchCodes": ["25.62"], "listedOn": "2026-01-20"},
    {"id": "f", "slug": "fuenf", "name": "5-Achs Technik", "district": "HTQ", "branchCodes": ["25.62"], "listedOn": "2026-01-05"},
    {"id": "t", "slug": "zwoelf", "name": "12-Achs Technik", "district": "ML", "branchCodes": ["25.62"], "listedOn": "2026-07-28"},
]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_phone_book_sort_and_envelope(adapter):
    # catches byte order (Öhler after Zimmer, baco after Zimmer, 12 before 5) and a bare array
    specs, runtime = _specs(adapter().generate(_model("directory")).files())
    status, body = runtime.run(specs["SPEC_FIND_COMPANIES"], ROWS, _q(sort="name"))
    assert status == 200
    assert [r["slug"] for r in body["items"]] == ["fuenf", "zwoelf", "acme", "baco", "oehler", "zimmer"]
    assert body["total"] == 6


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_paging_counts_all_rows(adapter):
    # catches a total that counts the page instead of every matching row
    specs, runtime = _specs(adapter().generate(_model("directory")).files())
    _, body = runtime.run(specs["SPEC_FIND_COMPANIES"], ROWS, _q(sort="name", pageSize=4, page=2))
    assert [r["slug"] for r in body["items"]] == ["oehler", "zimmer"]
    assert body["total"] == 6


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_list_filter_is_any_of(adapter):
    # catches a list parameter that keeps only its last value
    specs, runtime = _specs(adapter().generate(_model("directory")).files())
    _, body = runtime.run(specs["SPEC_FIND_COMPANIES"], ROWS, _q(districts=["HTQ", "SP"]))
    assert sorted(r["slug"] for r in body["items"]) == ["fuenf", "oehler", "zimmer"]


@pytest.mark.parametrize(
    ("query", "status", "code", "message"),
    [
        (_q(district="ML"), 400, "UNKNOWN_PARAMETER", "district is not a parameter of find-companies"),
        (_q(pageSize=51), 400, "INVALID_PARAMETER", "pageSize must be at most 50"),
        (_q(page="two"), 400, "INVALID_PARAMETER", "page must be an integer"),
    ],
)
def test_refusals(query, status, code, message):
    # catches an unknown key that is silently ignored, and an unchecked maximum or type
    specs, runtime = _specs(DjangoEventSourcingAdapter().generate(_model("directory")).files())
    got_status, body = runtime.run(specs["SPEC_FIND_COMPANIES"], ROWS, query)
    assert got_status == status
    assert body["error"] == "INVALID_INPUT"
    assert body["message"] == message
    assert body["details"] == {"errorCode": code, "query": "find-companies", "parameter": query and next(iter(query))}


def test_one_row_query_answers_an_envelope():
    # catches get-company-by-slug answering one object (or 404) instead of {items, total}
    specs, runtime = _specs(DjangoEventSourcingAdapter().generate(_model("directory")).files())
    _, body = runtime.run(specs["SPEC_GET_COMPANY_BY_SLUG"], ROWS, _q(slug="baco"))
    assert body == {"items": [ROWS[3]], "total": 1}
    _, body = runtime.run(specs["SPEC_GET_COMPANY_BY_SLUG"], ROWS, _q(slug="nobody"))
    assert body == {"items": [], "total": 0}


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_unannotated_queries_answer_an_envelope(adapter):
    # catches a bare array, a one-row query answering an object or 404, or an unpaged list
    files = adapter().generate(create_model(load_directory(EXAMPLES / "todo" / "model"))).files()
    runtime = types.ModuleType("query_runtime")
    exec(compile(files["shared/query.py"], "shared/query.py", "exec"), runtime.__dict__)
    source = "\n".join(
        line for line in files["tasks/finders.py"].splitlines()
        if not line.startswith(("from ", "import "))
    )
    scope: dict = {"run": runtime.run}
    exec(compile(source, "finders.py", "exec"), scope)
    rows = [{"id": f"t{n:03}", "title": f"task {n}"} for n in range(60)]
    _, body = runtime.run(scope["SPEC_GET_TASK"], rows, _q(id="t007"))
    assert body == {"items": [rows[7]], "total": 1}
    _, body = runtime.run(scope["SPEC_GET_TASK"], rows, _q(id="nobody"))
    assert body == {"items": [], "total": 0}
    _, body = runtime.run(scope["SPEC_LIST_TASKS"], rows, {})
    assert body["total"] == 60 and len(body["items"]) == 50


SEARCH_ROWS = [
    {"id": "A", "slug": "acme", "name": "Acme Fräsen", "city": "Lüdenbracht", "district": "ML", "branchCodes": ["28.41"],
     "branchTitles": ["Herstellung von Werkzeugmaschinen für die Metallbearbeitung"],
     "description": "Simultanfräsen und Drehen nach Zeichnung", "location": {"lat": 51.2195, "lng": -12.3727}},
    {"id": "B", "slug": "bergmann", "name": "Bergmann Gießerei", "city": "Olda", "district": "OQ", "branchCodes": ["24.51"],
     "branchTitles": ["Eisengießereien"], "description": "Grauguss und Sphäroguss für den Maschinenbau",
     "location": {"lat": 51.0289, "lng": -12.1486}},
    {"id": "C", "slug": "cramer", "name": "Altrup Werkzeug", "city": "Altrup", "district": "ML", "branchCodes": ["25.73", "28.41"],
     "branchTitles": ["Herstellung von Werkzeugen", "Herstellung von Werkzeugmaschinen für die Metallbearbeitung"],
     "description": "Stanzwerkzeuge und Vorrichtungen", "location": {"lat": 51.2988, "lng": -12.3287}},
]


def _search(query):
    specs, runtime = _specs(DjangoEventSourcingAdapter().generate(_model("search")).files())
    return runtime.run(specs["SPEC_FIND_COMPANIES"], SEARCH_ROWS, query)[1]


def test_folded_word_and_second_spelling_find_the_umlaut():
    # catches matching on raw text: neither fraesen nor frasen equals Fräsen byte for byte
    assert [r["id"] for r in _search(_q(q="fraesen"))["items"]] == ["A"]
    assert [r["id"] for r in _search(_q(q="frasen"))["items"]] == ["A"]


def test_typo_and_prefix_rules():
    # catches typo tolerance on short words (dron is 4 letters) and prefixes under 3 letters
    assert _search(_q(q="dron"))["items"] == []
    assert _search(_q(q="gi"))["items"] == []
    assert [r["id"] for r in _search(_q(q="gies"))["items"]] == ["B"]
    assert [r["id"] for r in _search(_q(q="Werkzueg"))["items"]][0] == "C"


def test_facets_ignore_their_own_filter():
    # catches facets counted after the district filter, which would hide the other districts
    body = _search(_q(q="werkzeug", districts=["OQ"]))
    assert body["items"] == []
    assert {f["value"] for f in body["facets"]["district"]} == {"ML"}


def test_validation_rejects_a_sort_on_an_unknown_column():
    # catches a sort key that names no read-model column passing silently (0008 lint)
    model = _model("directory")
    query = next(q for c in model.bounded_contexts for q in c.queries if q.name == "find-companies")
    rm = next(c for c in model.bounded_contexts if c.queries).read_model(query.read_model)
    assert q0008.validate(model) == []
    bad = dict(query.raw_parameters)
    props = dict(bad.get("properties") or {})
    props["sort"] = {**props["sort"], "enum": ["nosuchcolumn"]}
    object.__setattr__(query, "raw_parameters", {**bad, "properties": props})
    try:
        assert any("nosuchcolumn" in e for e in q0008.validate(model))
    finally:
        object.__setattr__(query, "raw_parameters", bad)
    assert rm is not None
