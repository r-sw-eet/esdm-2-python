# esdm-2-python

The **Python codegen** of the ESDM toolchain: it turns a business-process / domain model —
authored as **BPMN** (via [bpmn-2-esdm](https://github.com/r-sw-eet/bpmn-2-esdm), proposal 0003) or
written as an [ESDM](https://www.esdm.io/) model (Event-Sourced Domain Modeling — YAML documents
describing an event-sourced domain) — into a **real, runnable application**. It emits **Django** apps that implement the model with **CQRS**, an
**event-driven read side** and **event sourcing**, in one of two flavors:

| Target                          | Slug          | Event store                                                                               | Everything else |
|---------------------------------|---------------|-------------------------------------------------------------------------------------------|-----------------|
| `django-eventsourcing-postgres` | `python`      | PostgreSQL: one `eventstore` table, hash-chained                                          | MongoDB         |
| `django-eventsourcingdb`        | `python-esdb` | [EventSourcingDB](https://www.eventsourcingdb.io/) via the official `eventsourcingdb` SDK | MongoDB         |

Both serve the **same HTTP surface** (`POST /{context}/{command}`, `GET /{context}/{query}`,
409 on rejected domain rules, `/health`, the 0004 `/_dev/*` dev contract), so a client can't tell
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

Version: v0.3.0 (the wave 3 family release: merged library example, one numbers contract, all contract checks green;
the version lives in `src/esdm2python/__init__.py` and is stamped into every app's `modules.json`)

Implements blueprint 0.3 ([esdm-extensions/blueprint](https://github.com/r-sw-eet/esdm-extensions/blob/main/blueprint/BLUEPRINT.md)).

Conformance benchmark: esdm-bench.

## Status

**Working codegen.** The generator (model parser, the Django adapter with its two stores, CLI) lives under
[`src/esdm2python/`](src/esdm2python/). Point it at an ESDM model and it emits a complete, runnable
Django app:

```sh
python -m esdm2python.cli generate examples/todo   # default target -> examples/todo/generated/python/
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

Verified by generator unit tests (`pytest`) plus a smoke gate (`scripts/conformance.sh`, every
example × every target); the emitted `todo` app's own write-side GWT tests pass, and both full
stacks (Django + PostgreSQL; Django + EventSourcingDB + MongoDB) boot and serve the domain
surface + 0004 contract under `docker compose`.

## The two targets

**`django-eventsourcing-postgres`** (default) keeps its events in PostgreSQL: one `eventstore`
table, appended by the function `eventstore_append` under advisory lock 4711 (ids commit in
order, so a feed never skips a late commit), every row hash-chained to its predecessor
(`manage.py eventstore_verify` audits the chain, exit 1 names the first broken id), and every
append notifies the channel `eventstore`, which wakes the feeds.

**`django-eventsourcingdb`** keeps its events in **EventSourcingDB** (preconditions
`isSubjectPristine`, `isSubjectOnEventId`, EventQL for a boundary); the store brings its own
hash chain (`predecessorhash`).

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
  most 3 times with a jittered pause, then `409 CONCURRENCY_CONFLICT`; a create on a used subject
  is `409 SUBJECT_NOT_PRISTINE`. A store refusal is read from the answer (a schema refusal is not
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
  repaired, also across restarts.
- **Process managers** (`shared/pm_engine.py`, `shared/workers.py`): an instance's outbox goes
  out in order; a failing step or command counts per entry in the instance document, and the
  third halts that instance only (`halted: {command, event, error, attempts, since}`); its later
  events wait in `pm_<m>_inbox` while the other instances go on.
- **Reactions have one effect.** A policy or process manager sends its command caused by
  `<reactor>:<event>:<index>`; a create mints the UUIDv5 of that cause, and a mutate that finds
  the cause on its subject appends nothing. An outbound call carries the idempotency key
  `<cause>:<index>`.
- **Repair with `ops`** (in the image): `ops status` (exit 1 when halted or degraded), `ops retry
  <subscription>`, `ops skip <subscription> <eventId>`, `ops retry-instance <pm> <instance>`,
  `ops skip-instance <pm> <instance> <commandId>`. `GET /health` reads the same statuses:
  `status` keys `httpApi`, `eventStore`, `readStore`, `subscriptions`, `processes`, with
  `haltedSubscriptions`, `haltedProcesses` and `degraded`.
- **Reads** (`shared/query.py`, `shared/mongo.py`): list and search queries run the same scoring
  on both targets; a plain list is sorted, counted and cut by Mongo through a hidden sort copy
  per sorted text. The words a search index's rows hold live in `<collection>_vocabulary`, one
  document per word beside a version document; each process keeps a copy until the version moves.
  A row write adds the words it gained and drops each word it gave up once no row holds it (mark,
  check, then delete), and the start makes the vocabulary equal to the rows.

## Related projects

Standalone codegen — depends on no sibling repo. Around it:

| Repo                 | Role                                                                                                                                                        |
|----------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `../esdm-extensions` | the **spec repo** this codegen implements — proposals 0001 (state machines), 0002 (FEEL rules), 0003 (BPMN→ESDM), 0004 (domain-console contract)            |
| `../esdm-vue-reader` | the stack-agnostic **domain console** — point it at a running generated app; it consumes the 0004 contract the app emits                                    |
| `../esdm-2-symfony`  | the sibling PHP → Symfony codegen (reference for the target shape)                                                                                          |
| `../bpmn-2-esdm`     | the **BPMN → ESDM mapper** (proposal 0003) — draw the process, get the ESDM this codegen reads. One tool for the whole family; its output is stack-agnostic |

## Generate and run the `todo` app

```sh
pip install -e .                                   # PyYAML is the generator's only runtime dep
python -m esdm2python.cli generate examples/todo   # -> examples/todo/generated/python/

cd examples/todo/generated/python
docker compose up -d --build      # eventstore + readstore + api (:8080) + worker
curl -s -XPOST localhost:8080/tasks/add-task -d '{"title":"Buy milk"}'
curl -s localhost:8080/tasks/list-tasks
curl -s localhost:8080/_dev/catalog          # 0004 domain-console contract
docker compose exec api python manage.py eventstore_verify   # audit the event chain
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
cd examples/todo/generated/python
pip install -r requirements.txt
python -m pytest -q
```

## Develop the generator

```sh
pip install -e ".[dev]"
python -m pytest -q          # generator unit tests (model, FEEL, adapter)
scripts/conformance.sh       # regenerate every examples/* app, fail on empty/error
scripts/conformance-full.sh  # both conformance levels: C4, then level 2
```

`scripts/conformance-full.sh [app ...]` (default todo, directory, search, library) is the one entry
point for both conformance levels: C4 (`scripts/conformance_c4.py <app>`, ports 1813x) per app, then level 2, the load
conformance of the sibling `../esdm-bench` (`esdm-bench conform --target <t>`, ports 18170/18179) on
both targets: concurrent writers, search narrowing, read-model indexes, odd inputs. Every target
must pass both. Exit code 0 on a pass, 1 on a failed check. `L2_ONLY=1` skips C4.

## License

[MIT](LICENSE) © 2026 Ralf Süss
