# esdm-2-python

The **Python codegen** of the ESDM toolchain: it turns a business-process / domain model —
authored as **BPMN** (via [bpmn-2-esdm](https://github.com/r-sw-eet/bpmn-2-esdm), proposal 2001) or
written as an [ESDM](https://www.esdm.io/) model (Event-Sourced Domain Modeling — YAML documents
describing an event-sourced domain) — into a **real, runnable application**. It emits **Django** apps that implement the model with **CQRS**, an
**event-driven read side** and **event sourcing**, in one of two flavors:

| Target                          | Slug              | Event store                                                                               | Everything else |
|---------------------------------|-------------------|-------------------------------------------------------------------------------------------|-----------------|
| `django-eventsourcing-postgres` | `python-postgres` | PostgreSQL: one `eventstore` table, hash-chained                                          | MongoDB         |
| `django-eventsourcingdb`        | `python-esdb`     | [EventSourcingDB](https://www.eventsourcingdb.io/) via the official `eventsourcingdb` SDK | MongoDB         |

Both serve the **same HTTP surface** (`POST /{context}/{command}`, `GET /{context}/{query}`,
409 on rejected domain rules, `/health`, the 1003 `/_dev/*` dev contract), so a client can't tell
which backend is behind it. Both write the family's wire envelope (`data = { payload, nimbusMeta
}`, type `<domain>.<aggregate>.<event>`, subject `/<aggregate>/<id>`). The two targets share one
architecture: the runtime module map (proposal 1001) and the runtime contract (proposal 1002) of
`esdm-extensions`; only the event store port (`shared/store.py`) differs.

It is the sibling of `esdm-2-symfony` (PHP → Symfony +
`patchlevel/event-sourcing`) and `esdm-2-nimbus` (TypeScript → Nimbus): **same model in, an
equivalent event-sourced app out**, in a different stack.

> Draw the business process. The ESDM toolchain makes it run.

## The ESDM generator family

| Generator | Language / framework                                                     | Repository                                                     |
|-----------|--------------------------------------------------------------------------|----------------------------------------------------------------|
| symfony   | PHP / Symfony 7                                                          | [esdm-2-symfony](https://github.com/r-sw-eet/esdm-2-symfony)   |
| nimbus    | TypeScript / NestJS                                                      | [esdm-2-nimbus](https://github.com/r-sw-eet/esdm-2-nimbus)     |
| python    | Python / Django                                                          | [esdm-2-python](https://github.com/r-sw-eet/esdm-2-python)     |
| rust      | Rust                                                                     | [esdm-2-rust](https://github.com/r-sw-eet/esdm-2-rust)          |
| opencqrs  | Java / Spring + [spec repo](https://github.com/r-sw-eet/esdm-extensions) | [esdm-2-opencqrs](https://github.com/r-sw-eet/esdm-2-opencqrs) |

Version: v0.3.1 (blueprint 0.3.1: every target slug names its store, `python-postgres` and `python-esdb`;
the version lives in `src/esdm2python/__init__.py` and is stamped into every app's `modules.json`)

Implements blueprint 0.3 ([esdm-extensions/blueprint](https://github.com/r-sw-eet/esdm-extensions/blob/main/blueprint/BLUEPRINT.md)).

Conformance benchmark: esdm-bench.

## Status

**Working codegen.** The generator (model parser, the Django adapter with its two stores, CLI) lives under
[`src/esdm2python/`](src/esdm2python/). Point it at an ESDM model and it emits a complete, runnable
Django app:

```sh
python -m esdm2python.cli generate examples/todo   # default target -> examples/todo/generated/python-postgres/
python -m esdm2python.cli generate examples/todo --target django-eventsourcingdb
                                                   # -> examples/todo/generated/python-esdb/
python -m esdm2python.cli targets                  # list adapter targets
python -m esdm2python.cli targets --json           # name, description, slug - what esdm-studio reads
```

`bin/esdmgen <args>` runs the same CLI without needing `PYTHONPATH` or the right interpreter (it
prefers `.venv/bin/python`, else `python3`, and honours `$PYTHON`). That is how
[esdm-studio](https://github.com/r-sw-eet/esdm-studio) drives this generator.

The pipeline mirrors the sibling generators (`esdm-2-symfony`, `esdm-2-nimbus`): **load the ESDM
YAML → build a stack-neutral typed model → FEEL gate → the chosen adapter emits an in-memory file
tree → write to disk**. Everything upstream of the adapters is framework-agnostic; only the
adapters know their target stack. Generated output is disposable (gitignored) — regenerate it,
never edit by hand.

Verified by the tests of the family's catalog on real stores and on both targets
(`scripts/test.sh`), by a smoke gate that generates every example for every target and runs the
tests of the generated app (`scripts/conformance.sh`), and by the golden answers of the family
against a whole stack under `docker compose` (`scripts/conformance_c4.py`).

## The two targets

**`django-eventsourcing-postgres`** (default) keeps its events in PostgreSQL: one `eventstore`
table, appended by the function `eventstore_append_v1` under advisory lock 4711 (ids commit in
order, so a feed never skips a late commit), every row hash-chained to its predecessor
(`ops verify` checks the chain, exit 1 names the first broken id), and every
append notifies the channel `eventstore`, which wakes the feeds.

**`django-eventsourcingdb`** keeps its events in **EventSourcingDB** 1.3.0 or newer, over its v2 API
(preconditions `isSubjectPristine`, `isSubjectOnEventId`, EventQL for a boundary); the store brings
its own hash chain (`predecessorhash`). A proxy in front of the store must let the HTTP method
`QUERY` through.

On both, everything else is in **MongoDB**: the read models (`rm_<read model>`), the
subscriptions' cursors and statuses (`subscriptions`), the process-manager instances (`pm_<m>`)
and their parked events (`pm_<m>_inbox`), and the inbound call log (`inbound_calls`).

## Architecture (proposals 1001 and 1002)

Every app has the modules of the 1001 map, listed in its `modules.json` with their files and
functions (`../esdm-extensions/conformance/modules.py check <app> --mode enforce`):

- **One image, two roles.** `APP_ROLE=api` serves HTTP, `APP_ROLE=worker` runs the
  subscriptions and the process engine (no ports), `all` runs both for local debugging. Each
  role probes both stores at boot and exits 78 on a configuration error (a wrong credential, a
  missing database, an unknown host), never retries one for ever. The worker's healthcheck is
  `ops status --alive`; a halt never restarts it.
- **Writes** (`shared/write.py`): load the subject, fold, decide, append on a precondition (the
  subject pristine on a create, the version it read on a mutate). A lost race decides again, at
  most 3 times with a jittered pause (16 times for a boundary), then `409 CONCURRENCY_CONFLICT`; a
  create on a used subject is `409 SUBJECT_NOT_PRISTINE`. A command that publishes several events
  stores them in one append. The invariants of the aggregate and of the boundaries are judged on the
  state after the command; one that does not hold stores nothing (`409 INVARIANT_VIOLATION`). A store refusal is read from the answer (a schema refusal is not
  a lost race). A boundary write (0007) gets the store's guard: on PostgreSQL the check runs
  inside the append's transaction under the lock, on EventSourcingDB as an EventQL precondition.
- **Subscriptions** (`shared/feed.py`, `shared/cursor.py`, `shared/keyed.py`): every read model,
  policy, process manager and outbound handler reads the feed with its own cursor; ids
  `<rm>_1`, `policy_<p>_1`, `pm_<m>_1`, `handler_<h>_1`. Events run in lanes by key (one row,
  subject or instance in order, up to 16 lanes at once); the cursor moves over the gap-free
  prefix only. A read model row keeps `_position`, so an event folded twice changes nothing.
- **The failure rule** (1002, `shared/subscriptions.py`): an error is classified by type and by
  the store's own answer, never by message text. A transient failure (a lost race, a store that
  is gone) is retried with backoff up to 30 s and counts nothing; any other failure counts,
  durably per event in Mongo, and the third halts the subscription on that event. Decoding an
  event (its payload is checked against the declared field types), finding its lane key and the
  feed read itself run under the same rule (a failed read shows the event type `read-after`).
  The status shows the oldest failing event of all lanes; a halt stays shown until it is
  repaired, also across restarts. `ops skip` passes over one event and leaves the cursor where it is.
- **The cursor knows its event** (the id and hash of the last one): a worker whose event store is
  not the one its cursors were saved against ends at boot, or halts when it happens under it.
- **Timers wait for the feed**: a due timer fires only when its process manager has handled every
  event that was stored when the timer was found due.
- **Process managers** (`shared/process_manager.py`, `shared/process_engine.py`,
  `shared/workers.py`): the steps are pure functions, and each one is written with a single
  guarded update, so two workers apply it once. An instance's outbox goes out in order, at most
  8 instances at once. A failing step or command counts in the instance document, and the third
  failure halts that instance only (`halted: {command, event, error, attempts, since}`); its later
  events wait in `pm_<m>_inbox` while the other instances go on.
- **Reactions have one effect.** A policy or process manager sends its command caused by
  `<reactor>:<event>:<index>`; a create mints the UUIDv5 of that cause, and a mutate that finds
  the cause on its subject appends nothing. An outbound call carries the idempotency key
  `<cause>:<index>`.
- **Repair with `ops`** (in the image): `ops status` (exit 1 when halted or degraded), `ops retry
  <subscription>`, `ops skip <subscription> <eventId>`, `ops retry-instance <pm> <instance>`,
  `ops skip-instance <pm> <instance> <commandId>`, and on PostgreSQL `ops verify`. `GET /health` reads the same statuses:
  `status` keys `httpApi`, `eventStore`, `readStore`, `subscriptions`, `processes`, with
  `haltedSubscriptions`, `haltedProcesses` and `degraded`.
- **Reads** (`shared/query.py`, `shared/mongo.py`): list and search queries run the same scoring
  on both targets; a plain list is sorted, counted and cut by Mongo through a hidden sort copy
  per sorted text. The words a search index's rows hold live in `<collection>_vocabulary`, one
  document per word beside a version document; each process keeps a copy until the version moves.
  A row write adds the words it gained and drops each word it gave up once no row holds it (mark,
  check, then delete), and the start makes the vocabulary equal to the rows.
- **The read store is bounded** (`shared/mongo.py`): 100 connections per process, 5 s for a free
  one, 5 s to find a server, 10 s each to connect and for an answer. The driver has no life time of a
  connection, so its idle time of 30 s stands in. The driver repeats a read once: a read on a full
  pool fails after up to 10 s, and one of a server that went silent while it is connected after up
  to 20 s. A server that is gone is answered with 503 after 5 s.
- **Two compose files**: `compose.yaml` is for a server and starts nothing without the secret of the
  event store; `compose.override.yaml`, which a plain `docker compose up` reads too, has the local
  settings: a known secret, the stores on 127.0.0.1 and the domain console (`DEV_CONSOLE=true`).
- **Connections to PostgreSQL** (`shared/store.py`): at most 10 for all processes of the api, and for the
  worker 13 and one that listens for appends in its parent process, which wakes the others over a pipe. The
  server ends a read after 10 s and an append after its deadline; a call that was given up keeps its place
  until then, so a blocked table never costs more connections. `DB_POOL_SIZE` and `DB_FEED_POOL_SIZE` set
  the share of one process.
- **Idle connections** (`gunicorn.conf.py`): each process keeps up to 1000 kept-alive connections
  open; `GUNICORN_WORKER_CONNECTIONS` changes it.

## Related projects

Standalone codegen — depends on no sibling repo. Around it:

| Repo                 | Role                                                                                                                                                        |
|----------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `../esdm-extensions` | the **spec repo** this codegen implements — proposals 0001 (state machines), 0002 (FEEL rules), 2001 (BPMN→ESDM), 1003 (domain-console contract)            |
| `../esdm-vue-reader` | the stack-agnostic **domain console** — point it at a running generated app; it consumes the 1003 contract the app emits                                    |
| `../esdm-2-symfony`  | the sibling PHP → Symfony codegen (reference for the target shape)                                                                                          |
| `../bpmn-2-esdm`     | the **BPMN → ESDM mapper** (proposal 2001) — draw the process, get the ESDM this codegen reads. One tool for the whole family; its output is stack-agnostic |

## Generate and run the `todo` app

```sh
pip install -e .                                   # PyYAML is the generator's only runtime dep
python -m esdm2python.cli generate examples/todo   # -> examples/todo/generated/python-postgres/

cd examples/todo/generated/python-postgres
docker compose up -d --build      # eventstore + readstore + api (:8080) + worker
curl -s -XPOST localhost:8080/tasks/add-task -d '{"title":"Buy milk"}'
curl -s localhost:8080/tasks/list-tasks
curl -s localhost:8080/_dev/catalog          # 1003 domain-console contract
docker compose exec worker ops verify                        # check the event chain (PostgreSQL)
docker compose exec worker ops status                        # subscriptions and process instances
```

Same app on the EventSourcingDB + MongoDB stack:

```sh
python -m esdm2python.cli generate examples/todo --target django-eventsourcingdb
cd examples/todo/generated/python-esdb
docker compose up -d --build      # eventstore + readstore + api (:8080) + worker
```

The emitted app's own write-side lifecycle tests (in-memory, no database):

```sh
cd examples/todo/generated/python-postgres
pip install -r requirements.txt
python -m pytest -q
```

## Develop the generator

```sh
pip install -e ".[dev]"
scripts/test.sh                              # the core tier, on stores it starts and removes itself
scripts/test.sh --full                       # both tiers: also the long and the exhaustive tests
scripts/test.sh tests/test_vectors.py -k feel   # single tests
ruff check src tests scripts && mypy         # lint and types
scripts/conformance.sh                       # regenerate every examples/* app, fail on empty/error
scripts/conformance-full.sh                  # both conformance levels: C4, then level 2
```

The tests need Docker. No test is skipped: a missing store is a failure. `scripts/stores.sh up`
starts the stores and prints the variables the tests read, `scripts/stores.sh down` removes them;
with the variables set, `scripts/test.sh` uses these stores. A test that proves an entry of the
family's catalog (`../esdm-extensions/blueprint/tests.md`) has its ID in a comment above it, so
`grep -rn "blueprint-test: <ID>" tests` finds it.

The tests and the conformance scripts read the spec repo from `ESDM_EXTENSIONS`; unset, from a copy of
`../esdm-extensions` at tag v0.3.1 that `scripts/spec-pin.sh` makes in `../esdm-extensions-pin/v0.3.1/` (`scripts/test.sh` runs it).

`scripts/conformance_c4.py <app>` compares the answers by their JSON text, so `10.0` is not `10`.

`scripts/conformance-full.sh [app ...]` (default todo, directory, search, library, external-systems) is the one entry
point for both conformance levels: C4 (`scripts/conformance_c4.py <app>`, ports 1813x) per app, then level 2, the load
conformance of the sibling `../esdm-bench` (`esdm-bench conform --target <t>`, ports 18170/18179) on
both targets: concurrent writers, search narrowing, read-model indexes, odd inputs. Every target
must pass both. Exit code 0 on a pass, 1 on a failed check. `L2_ONLY=1` skips C4.

## Roadmap

- [ ] **Event-sourcing and CQRS framework.** The generated app uses no such framework yet: its runtime is plain
  code over a thin store. A mature Python framework or package will be adopted once one is found worthy, which
  means it can meet the family blueprint on both targets. Until then, existing frameworks serve as inspiration.

## License

[MIT](LICENSE) © 2026 Ralf Süss
