"""A search page is scored over slim candidates and its rows are read whole afterwards. A row
that changed in between leaves the page when it is gone or no longer a hit (its filter or its
words); the total and the facets stay as scored. Each test names the wrong implementation it
catches."""

from __future__ import annotations

import copy

from esdm2python.runtime import query

from test_read_perf import _q

SPEC = {
    "name": "find-works", "list": True, "key": "id", "fields": {"id": "text"},
    "search": {"fields": [("name", 2.0), ("notes", 1.0)]},
    "facets": ["city"],
    "constraints": [
        {"params": ["city"], "fields": ["city"], "test": lambda row, values: row.get("city") == values["city"]},
    ],
    "params": {
        "q": {"type": "string"},
        "city": {"type": "string"},
        "page": {"type": "integer", "default": 1},
        "pageSize": {"type": "integer", "default": 50},
    },
}
ROWS = [
    {"id": "a", "name": "Metallbau Kunz", "notes": "", "city": "Olda"},
    {"id": "b", "name": "Metallbau Groß", "notes": "", "city": "Olda"},
    {"id": "c", "name": "Metallbau Nord", "notes": "", "city": "Siegal"},
]


class Store:
    """Hands out slim candidates; `change` runs after the scoring read, before the whole read."""

    slim = True

    def __init__(self, rows: list[dict], change) -> None:
        self.rows_ = copy.deepcopy(rows)
        self.change = change

    def vocabulary(self):
        found: set[str] = set()
        for row in self.rows_:
            found |= set(query.stored_words(SPEC["search"], row)[0])
        return found, set()

    def _changed(self) -> None:
        if self.change is not None:
            change, self.change = self.change, None
            change(self.rows_)

    def find(self, words, filters, fields=None):
        keys = next((value for op, _, value in filters if op == "in"), None)
        if keys is not None:
            return [dict(row) for row in self.rows_ if row["id"] in keys]
        slim = [{k: v for k, v in row.items() if fields is None or k in fields} for row in self.rows_]
        self._changed()
        return slim

    def candidates(self, words, filters, fields):
        wanted = {w for group in words for w in group}
        out = []
        for row in self.rows_:
            stored, _ = query.field_words(SPEC["search"], row)
            kept = {name: (set(first) & wanted, set(second) & wanted) for name, (first, second) in stored.items()}
            if all(any(set(group) & (first | second) for first, second in kept.values()) for group in words):
                out.append(query.Candidate({k: row[k] for k in fields if k in row}, kept))
        self._changed()
        return out


def _row(rows: list[dict], key: str) -> dict:
    return next(row for row in rows if row["id"] == key)


def _ids(body: dict) -> list[str]:
    return [row["id"] for row in body["items"]]


def test_a_row_whose_words_no_longer_match_leaves_the_search_page():
    # catches a page that shows a row under a query text its fresh text does not hold
    def rename(rows):
        _row(rows, "b")["name"] = "Holzbau Groß"

    status, body = query.run_store(SPEC, Store(ROWS, rename), _q(q="metallbau"))
    assert status == 200 and _ids(body) == ["a", "c"]
    assert len(body["hits"]) == 2
    assert body["total"] == 3  # as scored
    assert body["facets"]["city"] == [{"value": "Olda", "count": 2}, {"value": "Siegal", "count": 1}]


def test_a_row_that_left_the_filter_leaves_the_search_page():
    # catches a page filtered by city that shows a row moved to another city
    def move(rows):
        _row(rows, "a")["city"] = "Habel"

    _, body = query.run_store(SPEC, Store(ROWS, move), _q(q="metallbau", city="Olda"))
    assert _ids(body) == ["b"]
    assert body["total"] == 2 and len(body["hits"]) == 1


def test_a_row_that_left_the_filter_leaves_a_page_without_query_text():
    # catches the slim list (no words) keeping a row its filter no longer admits
    def move(rows):
        _row(rows, "b")["city"] = "Habel"

    _, body = query.run_store(SPEC, Store(ROWS, move), _q(city="Olda"))
    assert _ids(body) == ["a"]
    assert body["total"] == 2
    assert body["facets"]["city"] == [{"value": "Olda", "count": 2}, {"value": "Siegal", "count": 1}]


def test_a_removed_row_leaves_the_page_and_a_changed_hit_stays():
    # catches a re-check that drops a row which changed but still is a hit
    def change(rows):
        rows[:] = [row for row in rows if row["id"] != "c"]
        _row(rows, "a")["notes"] = "jetzt mit Zerspanung"

    _, body = query.run_store(SPEC, Store(ROWS, change), _q(q="metallbau"))
    assert _ids(body) == ["a", "b"]
    assert body["items"][0]["notes"] == "jetzt mit Zerspanung"  # the row as it is now
    assert body["total"] == 3


def test_an_unchanged_store_answers_as_the_full_rows_do():
    # catches a re-check that changes the answer when nothing moved
    for q in ({"q": "metallbau"}, {"q": "kunz"}, {"city": "Olda"}, {"q": "metallbau", "city": "Siegal"}, {}):
        assert query.run_store(SPEC, Store(ROWS, None), _q(**q))[1] == query.run(SPEC, ROWS, _q(**q))[1], q
