"""The family constants of the emitted PG store (blueprint section 4)."""

from __future__ import annotations

import pathlib

import pytest


def test_family_constants_in_the_pg_store_source() -> None:
    """FEED_PAGE, POLL_INTERVAL_MS, PG_CONNECT_TIMEOUT_MS, the pool sizes and the locks
    hold the family values (blueprint section 4)."""
    source = pathlib.Path("src/esdm2python/adapters/django/stores.py").read_text()
    assert "FEED_PAGE = 100" in source, "the PG feed page is 100 (blueprint FEED_PAGE)"
    assert "POLL_INTERVAL_MS = 2000" in source, "the PG poll interval is 2 s (blueprint POLL_INTERVAL_MS)"
    assert "PG_CONNECT_TIMEOUT_MS = 5000" in source, "PG connect timeout 5 s, below the 10 s read deadline"
    assert "APPEND_LOCK = 4711" in source and "SCHEMA_LOCK = 4712" in source
    assert "COMMAND_POOL = 10" in source and "FEED_POOL = 3" in source


@pytest.mark.parametrize("target", ["postgres", "esdb"])
def test_the_read_store_pool_is_explicit(target: str) -> None:
    """The Mongo client names its pool size, 100 on every target (blueprint section 4)."""
    from esdm2python.adapters.django import DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter
    from support import files

    adapter = DjangoEventSourcingAdapter if target == "postgres" else DjangoEventSourcingDbAdapter
    readers = [text for path, text in files(adapter, "library").items() if "MongoClient(" in text and "tests/" not in path]
    assert readers, "the app builds a Mongo client"
    assert all("maxPoolSize=100" in text for text in readers)


COMMON = {"DETERMINISTIC_ATTEMPTS": "3", "INITIAL_DELAY_MS": "500", "MAX_DELAY_MS": "30_000",
          "DEGRADED_AFTER_MS": "300_000", "MUTATE_ATTEMPTS": "3", "IN_FLIGHT": "16", "WINDOW": "1024",
          "SAVE_EVERY_MS": "100", "RELEASE_POLL_MS": "1000", "HEARTBEAT_EVERY_MS": "5000",
          "HEARTBEAT_STALE_MS": "30_000", "HEALTH_READ_DEADLINE_MS": "2000", "READ_DATABASE": '"app"',
          "TICK_MS": "250", "MAX_DISPATCHES": "8", "HALTED_LIST_CAP": "100", "HANDLER_ROUNDS": "2",
          "OUTBOUND_TIMEOUT_MS": "10_000", "EXPORT_INTERVAL_MS": "10_000"}
PER_TARGET = {"postgres": {"READ_DEADLINE_MS": "10_000", "WRITE_DEADLINE_MS": "20_000", "POLL_INTERVAL_MS": "2000",
                           "PG_CONNECT_TIMEOUT_MS": "5000", "FEED_PAGE": "100", "APPEND_BATCH": "32"},
              "esdb": {"STALL_MS": "10_000"}}
OLD_NAMES = ("INITIAL_DELAY", "MAX_DELAY", "DEGRADED_AFTER", "ATTEMPTS", "SAVE_EVERY", "RESUME_EVERY", "BEAT_EVERY",
             "ALIVE_WITHIN", "HEALTH_DEADLINE", "STALL", "READ_DEADLINE", "WRITE_DEADLINE", "POLL_INTERVAL",
             "MAX_FAILURES")


@pytest.mark.parametrize("target", ["postgres", "esdb"])
def test_the_emitted_app_names_every_family_constant(target: str) -> None:
    """Each blueprint constant is one named assignment with the blueprint value, in ms where the
    name says so; none of the older second-valued names is left."""
    import re

    from esdm2python.adapters.django import DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter
    from support import files

    adapter = DjangoEventSourcingAdapter if target == "postgres" else DjangoEventSourcingDbAdapter
    source = "\n".join(text for name in ("library", "external-systems") for path, text in files(adapter, name).items()
                       if path.endswith(".py"))
    wanted = COMMON | PER_TARGET[target]
    missing = [f"{n} = {v}" for n, v in wanted.items() if not re.search(rf"^{n} = {re.escape(v)}(?!\w)", source, re.M)]
    assert not missing
    stale = [n for n in OLD_NAMES if re.search(rf"^{n} = ", source, re.M)]
    assert not stale
