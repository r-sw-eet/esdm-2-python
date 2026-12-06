"""A typo search measures each pair of query word and stored word once per process. Measured
before: the bench's search reads spent a third of the web CPU in `osa`, once per row, field and
stored word on every request, while nimbus keeps those verdicts in a per-process cache."""

from __future__ import annotations

from test_read_perf import _q
from test_search_reads import Store, _rows, _setup

TYPO_QUERIES = ("maschinenbou", "zerspanungg", "metalbau olda", "fraesrei")


def _counted(runtime) -> list[int]:
    calls = [0]
    original = runtime.osa_distance

    def osa_distance(a, b, limit):
        calls[0] += 1
        return original(a, b, limit)

    runtime.osa_distance = osa_distance
    return calls


def test_a_typo_search_measures_each_word_pair_once():
    # catches `osa` rerun per row and field: 300 rows sharing a few words cost thousands of calls
    runtime, spec = _setup()
    rows = _rows(300)
    store = Store(runtime, spec, rows)
    calls = _counted(runtime)
    vocabulary = store.vocabulary()[0]
    asked = {w for q in TYPO_QUERIES for w in runtime.words(q)}
    runtime.run_store(spec, store, _q(q=TYPO_QUERIES[0]))
    assert calls[0] <= len(vocabulary)
    for q in TYPO_QUERIES:
        runtime.run_store(spec, store, _q(q=q))
    first_round = calls[0]
    assert first_round <= len(asked) * len(vocabulary)
    for q in TYPO_QUERIES:  # visitors repeat their queries: no word pair is measured again
        runtime.run_store(spec, store, _q(q=q))
    assert calls[0] == first_round


def test_the_cached_verdicts_answer_like_the_plain_distance():
    # catches a cache keyed without the allowed distance, so a 2-typo verdict answers a 1-typo word
    runtime, spec = _setup()
    rows = _rows(300)
    for q in (*TYPO_QUERIES, "metallbau", "muller", "mech", "xylophon"):
        params = _q(q=q, pageSize=50)
        assert runtime.run_store(spec, Store(runtime, spec, rows), params) == runtime.run(spec, rows, params), q
    assert runtime._typo("olda", "olpa", 1) and not runtime._typo("olda", "oxpa", 1)
    assert runtime._typo("olda", "oxpa", 2)
