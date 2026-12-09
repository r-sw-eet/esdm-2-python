"""The numbers a generated app runs with, and the bounds of its memos, sends and reads."""

from __future__ import annotations

import yaml
from family_app import ESDB
from live import both, live_app, on_esdb

COMMON = {
    "shared.subscriptions": {"DETERMINISTIC_ATTEMPTS": 3, "INITIAL_DELAY_MS": 500, "MAX_DELAY_MS": 30_000,
                             "UNREADABLE_ERROR": "unreadable error", "CAUSE_DEPTH": 32, "DEGRADED_AFTER_MS": 300_000,
                             "HALTED_LIST_CAP": 100, "STANDSTILL_MS": 30_000},
    "shared.keyed": {"IN_FLIGHT": 16, "WINDOW": 1024, "SAVE_EVERY_MS": 100},
    "shared.feed": {"RELEASE_POLL_MS": 1000},
    "shared.app": {"HEARTBEAT_STALE_MS": 30_000, "HEALTH_READ_DEADLINE_MS": 2000},
    "shared.management.commands.worker": {"HEARTBEAT_EVERY_MS": 5000},
    "shared.query": {"FOLDED_LIMIT": 50_000, "FACTOR_LIMIT": 200_000},
    "shared.write": {"MUTATE_ATTEMPTS": 3},
    "shared.process_manager": {"COMMIT_RACES": 16},
    "shared.process_engine": {"TICK_MS": 250, "MAX_DISPATCHES": 8, "MAX_WAKE_MS": 3_600_000},
    "shared.rows": {"UPGRADE_BATCH": 500, "DELETED_KEEP_MS": 86_400_000, "DELETED_SWEEP_MS": 3_600_000},
    "shared.inputs": {"MAX_BODY_DEPTH": 100},
    "shared.external": {"HANDLER_ROUNDS": 2, "HANDLER_ROUND_PAUSE_MS": 1000, "OUTBOUND_TIMEOUT_MS": 10_000},
    "shared.otel": {"EXPORT_INTERVAL_MS": 10_000},
    "shared.mongo": {"READ_DATABASE": "app"},
}
OF_ESDB = {"shared.store": {"STALL_MS": 10_000}}
OF_POSTGRES = {"shared.store": {
    "READ_DEADLINE_MS": 10_000, "WRITE_DEADLINE_MS": 20_000, "PG_CONNECT_TIMEOUT_MS": 5000, "FEED_PAGE": 100, "POLL_INTERVAL_MS": 2000,
    "APPEND_BATCH": 32, "APPEND_LOCK": 4711, "SCHEMA_LOCK": 4712, "SCHEMA_LOCK_TIMEOUT_MS": 2000, "VERIFY_PAGE": 5000,
    "IDLE_TRANSACTION_MS": 5000, "COMMAND_POOL": 10, "FEED_POOL": 3}}
HEALTHCHECK = {"interval": "30s", "timeout": "5s", "retries": 3, "start_period": "120s", "start_interval": "1s"}


# blueprint-test: S4.constants-have-their-values
@both
def test_every_constant_has_its_value(target):
    wanted = COMMON | (OF_ESDB if target == ESDB else OF_POSTGRES)
    with live_app(target, events=False) as app:
        got = app.ask("""
import importlib
return {module: {name: getattr(importlib.import_module(module), name, None) for name in names} for module, names in input.items()}
""", {module: list(names) for module, names in wanted.items()})
        services = yaml.safe_load(app.files["compose.yaml"])["services"]
    assert got == wanted
    for name, service in services.items():
        assert {k: v for k, v in service["healthcheck"].items() if k != "test"} == HEALTHCHECK, name
    for role in ("api", "worker"):
        told = services[role]
        assert (told["cpus"], told["mem_limit"], told["environment"]["MONGO_DB"]) == ("2", "1g", "app"), role


# blueprint-test: R5-2.mongo-bounds-are-set
@both
def test_the_mongodb_client_has_its_bounds(target):
    with live_app(target, events=False) as app:
        got = app.ask("""
options = get_db().client.options.pool_options
return [options.max_pool_size, options.wait_queue_timeout, options.max_idle_time_seconds, options.connect_timeout, options.socket_timeout]
""")
    assert got == [100, 5, 30, 10, 10]


# blueprint-test: R8-1.exhausted-pool-is-transient
@both
def test_no_free_connection_of_the_read_store_in_time_is_an_outage_not_an_error(target):
    with live_app(target, "0009-search-index", events=False) as app:
        got = app.ask("""
boot()
size = get_db().client.options.pool_options.max_pool_size
rows = coll("held")
rows.insert_one({"a": 1})
pool = next(iter(get_db().client._topology._servers.values())).pool
release = threading.Event()
def hold():
    with pool.checkout():
        release.wait()
holders = [background(hold) for _ in range(size)]
until(lambda: pool.active_sockets == size)
# the driver reads once more after the first wait, and waits again
asked = background(lambda: rows.find_one({}))
answer = get("/listing/find-companies")
asked.thread.join()
during = [rule.classify(asked.error), answer.status, answer.body.get("details", {}).get("errorCode")]
release.set()
for holder in holders:
    holder.thread.join()
return {"during": during, "after": get("/listing/find-companies").status}
""")
    assert got == {"during": ["transient", 503, "STORE_UNAVAILABLE"], "after": 200}


# blueprint-test: R3-4.live-index-conflict-is-misconfigured
@on_esdb
def test_an_index_conflict_of_a_real_mongodb_is_misconfigured(target):
    with live_app(target, events=False) as app:
        got = app.ask("""
rows = coll("conflicts")
rows.create_index([("a", 1)], name="by_a")
errors = [thrown(lambda: rows.create_index(keys, name=name)) for keys, name in (([("b", 1)], "by_a"), ([("a", 1)], "a_again"))]
return [[error.code, rule.configuration(error)] for error in errors]
""")
    assert got == [[86, True], [85, True]]


# blueprint-test: R3-4.index-conflict-code-68-is-misconfigured
@on_esdb
def test_the_index_conflict_68_is_misconfigured(target):
    with live_app(target, events=False) as app:
        got = app.ask("""
from pymongo.errors import OperationFailure
return rule.configuration(OperationFailure("Index with name: by_a already exists", 68))
""")
    assert got is True


# blueprint-test: S4.memos-are-bounded-and-cleared-whole
@on_esdb
def test_a_full_memo_is_cleared_whole_and_answers_stay_the_same(target):
    with live_app(target, events=False) as app:
        got = app.ask("""
from shared import query
copy_, typo = query.sort_copy, query._typo
name = lambda i: f"Öl {i}"
for i in range(query.FOLDED_LIMIT):
    copy_(name(i))
sort = [len(copy_.memo)]
plain = copy_.__wrapped__
sort += [copy_(name(query.FOLDED_LIMIT)) == plain(name(query.FOLDED_LIMIT)), len(copy_.memo), copy_(name(0)) == plain(name(0)), len(copy_.memo)]
measured, real = [], query.osa_distance
def measure(*args):
    measured.append(args)
    return real(*args)
query.osa_distance = measure
pair = ("hammerwerk", "hammerwerke", 2)
first = typo(*pair)
typo(*pair)
factor = [len(measured)]
for i in range(1, query.FACTOR_LIMIT):
    typo("hammerwerk", f"wort{i}", 2)
factor.append(len(typo.memo))
typo("hammerwerk", "noch eins", 2)
factor.append(len(typo.memo))
before = len(measured)
again = typo(*pair)
return {"sort": sort, "factor": [*factor, len(measured) - before, again is first is True, len(typo.memo)]}
""")
    assert got == {"sort": [50_000, True, 1, True, 2], "factor": [1, 200_000, 1, 1, True, 2]}


# blueprint-test: S5.independent-reads-run-together
@both
def test_the_independent_reads_of_a_search_run_together(target):
    # what each request has to do one after the other, and how many reads that is in all: the facets of a
    # search by words are counted from the rows it read for its words
    asked = {"q=hammerwerk&districts=ML&branch=25": (3, 3), "sort=distance&near=51,7&districts=ML": (2, 4),
             "near=51,7&districts=ML": (1, 3), "districts=ML": (1, 3)}
    with live_app(target, "0009-search-index", events=False) as app:
        got = app.ask("""
from listing import projections
boot()
for n, district in enumerate(["ML", "OQ", "SJ"]):
    one = f"c{n}"
    data = {"id": one, "slug": one, "name": "Hammerwerk", "city": "Olda", "district": district, "branchCodes": ["25"], "branchTitles": ["Lager"],
            "description": "x", "lat": 51, "lng": 7 + n, "listedOn": "2026-01-01"}
    projections.project_companies(store_event("directory.company.listed", f"/company/{one}", data, n + 1))
get("/listing/find-companies")
reads = []
def slow(call):
    reads.append(call.op)
    wait(200)
on_mongo(slow)
def timed(request):
    reads.clear()
    start = time.monotonic()
    answer = get("/listing/find-companies?" + request)
    return {"status": answer.status, "facets": len(answer.body.get("facets") or {}), "reads": len(reads), "ms": (time.monotonic() - start) * 1000}
every = []
for request in input:
    timed(request)
    every.append(timed(request))
return every
""", list(asked))
    for told, (steps, reads) in zip(got, asked.values(), strict=True):
        assert told["status"] == 200 and told["facets"] > 0 and told["reads"] == reads, told
        assert told["ms"] < (steps + 1) * 200, (told, steps)


# blueprint-test: S4.eight-instances-send-at-once
@both
def test_eight_instances_of_all_process_managers_send_at_once(target):
    with live_app(target, events=False) as app:
        got = app.ask("""
import dataclasses
from shared import process_engine
first = LoanWatch()
second = process_engine.ProcessManager(dataclasses.replace(first.definition, name="loan-guard"), first.engine.send)
second.ensure_indexes()
managers = [first.engine, second]
sent, open_, lock = [], [], threading.Lock()
def held(command):
    go = threading.Event()
    with lock:
        sent.append(command["id"])
        open_.append(go)
    go.wait()
for manager in managers:
    manager.send = held
    for n in range(12):
        manager.instances.insert_one(base(_id=f"l{n}", outbox=[{**CHARGE, "id": f"{manager.definition.name}:l{n}:1:0"}]))
def tick():
    for manager in managers:
        background(lambda manager=manager: manager.tick(first.feed))
tick()
until(lambda: len(open_) >= 8)
wait(500)
at_once = [len(open_)]
while len(sent) < 24 or open_:
    with lock:
        now, open_[:] = list(open_), []
    for go in now:
        go.set()
    until(lambda: len(open_) >= min(8, 24 - sum(at_once)), 5000)
    wait(300)
    if open_:
        at_once.append(len(open_))
    elif sum(at_once) < 24:
        tick()
tick()
wait(500)
return {"atOnce": at_once, "sent": len(sent), "different": len(set(sent))}
""")
    assert got == {"atOnce": [8, 8, 8], "sent": 24, "different": 24}
