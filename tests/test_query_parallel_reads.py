"""Independent reads of one request run at once (blueprint query `run`): a list page and its facet
counts are read side by side, so a page with facets takes about the slower read, not their sum."""

from __future__ import annotations

import time

from test_read_perf import _q
from test_search_reads import _rows, _setup


class SlowStore:
    """A store whose page read and facet read each take 0.3 s."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    def page(self, filters, order, offset, limit):
        time.sleep(0.3)
        return self.rows[offset:offset + limit], len(self.rows)

    def facets(self, groups):
        time.sleep(0.3)
        return {field: {} for field in groups}

    def vocabulary(self):
        return set(), set()


def test_a_page_and_its_facet_counts_are_read_at_once():
    runtime, spec = _setup()
    assert spec.get("facets"), "the search example's finder counts facets"
    store = SlowStore(_rows(20))
    began = time.monotonic()
    status, body = runtime.run_store(spec, store, _q(pageSize=5))
    took = time.monotonic() - began
    assert status == 200 and len(body["items"]) == 5 and "facets" in body
    assert took < 0.5, took
