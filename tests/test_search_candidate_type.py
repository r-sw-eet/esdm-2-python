"""A slim search candidate is its own type: the runtime tells it from a full row by that type,
never by a key in the row, so a read model may hold any field without changing its answers."""

from __future__ import annotations

import pytest

from esdm2python.adapters.django.adapter import DjangoEventSourcingAdapter
from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from esdm2python.runtime import query

from test_read_perf import _files, _q

SPEC = {
    "name": "find-works", "list": True, "key": "id", "fields": {"id": "text"},
    "search": {"fields": [("name", 2.0), ("notes", 1.0)]},
    "params": {
        "q": {"type": "string"},
        "page": {"type": "integer", "default": 1},
        "pageSize": {"type": "integer", "default": 50},
    },
}
ROWS = [
    {"id": "a", "name": "Metallbau Kunz", "notes": "Olda", "_fields": {}},
    {"id": "b", "name": "Holzbau", "notes": "Metallbau als Partner", "_fields": {"name": "x"}},
    {"id": "c", "name": "Zerspanung", "notes": "", "_fields": None},
]


def _answer(rows: list[dict], q: str) -> dict:
    return query.answer(SPEC, rows, query.parse_params(SPEC, _q(q=q)))


def test_a_full_row_is_matched_by_its_text_whatever_its_fields_are_called():
    # catches a row taken for a slim candidate because it holds a dict under "_fields"
    found = _answer(ROWS, "metallbau")
    assert [row["id"] for row in found["items"]] == ["a", "b"]
    assert [hit["matchedIn"] for hit in found["hits"]] == [["name"], ["notes"]]
    assert found["items"][0]["_fields"] == {}


class _Store:
    """A store that answers a search with candidates: no text, only the matchable words."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows_ = rows

    def vocabulary(self):
        found: set[str] = set()
        for row in self.rows_:
            found |= set(query.stored_words(SPEC["search"], row)[0])
        return found, set()

    def find(self, words, filters, fields=None):
        keys = next((value for op, _, value in filters if op == "in"), None)
        return [row for row in self.rows_ if keys is None or row["id"] in keys]

    def candidates(self, words, filters, fields):
        wanted = {w for group in words for w in group}
        out = []
        for row in self.rows_:
            stored, _ = query.field_words(SPEC["search"], row)
            kept = {name: (set(first) & wanted, set(second) & wanted) for name, (first, second) in stored.items()}
            if all(any(set(group) & (first | second) for first, second in kept.values()) for group in words):
                out.append(query.Candidate({"id": row["id"]}, kept))
        return out


def test_candidates_answer_as_the_full_rows_do():
    for q in ("metallbau", "kunz olda", "holzbau partner", "zebra"):
        assert query.run_store(SPEC, _Store(ROWS), _q(q=q)) == query.run(SPEC, ROWS, _q(q=q)), q


def test_a_candidate_is_matched_by_its_words_not_by_its_fields():
    slim = query.Candidate({"id": "a", "name": "nothing of the query"}, {"name": ({"metallbau"}, set())})
    assert _answer([slim], "metallbau")["total"] == 1
    assert _answer([dict(slim)], "metallbau")["total"] == 0


@pytest.mark.parametrize("adapter", [DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter])
def test_the_store_hands_candidates_over_as_their_own_type(adapter):
    files = _files(adapter, "search")
    mongo = files["shared/mongo.py"]
    assert "out.append(Candidate(row, spellings))" in mongo
    for source in (mongo, files["shared/query.py"]):
        assert '"_fields"' not in source and "FIELDS]" not in source
