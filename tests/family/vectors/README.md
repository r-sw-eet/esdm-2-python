# Shared vectors

Inputs and expected results of the family's pure functions. All seven generators run every file, so the same input gives
the same result in every language.

## Format

One file per suite, `<suite>.json`:

```json
{
  "suite": "delay",
  "function": "failure.delay",
  "description": "...",
  "cases": [{ "id": "n-1", "input": { "n": 1 }, "expect": { "value": 500 } }]
}
```

- `function` names the functions under test, by their ids in the module map
  ([conformance/module-map.json](../../conformance/module-map.json)) where they have one. `feel.evaluate` stands for parse,
  check and evaluate together; the `runner-...` suites name a step of the conformance runner.
- `data` (some suites, between `description` and `cases`): what all cases share, such as rows or a schema.
- `expect` is `{"value": ...}` or `{"error": "<CODE>", ...}`. `"value": null` is a result, not a missing one.
- Case ids are stable within their suite.

| Suite | Input | Expect |
|---|---|---|
| `safe-id` | `id`: the JSON value the caller sent | `value` true, or INVALID_ID |
| `minted-id-v5` | `causation` | the UUID text |
| `causation-id` | `reactor`, `eventId`, `index` | the text |
| `outbox-id` | `manager`, `instance`, `trigger`, `index` | the text |
| `arming-id` | `manager`, `instance`, `timer`, `trigger` | the UUID as text |
| `delay` | `n`, from 1 | milliseconds |
| `lifecycle` | `name` of the command, `annotation` (the value of `esdm-extensions.io/lifecycle`, or null) | `create`, `mutate` or `delete`; or LIFECYCLE: refused at generation |
| `timer-due` | `from` (UTC), `value` and `unit` of an `after` | the due time |
| `store-time` | `time`, as a store writes it | the instant in UTC with milliseconds, the rest cut off |
| `hash-chain` | `id`, `subject`, `type`, `source`, `correlation`, `causation`, `data`, `time` of one event, below | `predecessorHash` and `hash` |
| `sort-copy`, `words` | `text` | the text; the list of words |
| `stem` | `word` | the stem |
| `osa-distance` | `a`, `b`, `max` | the distance; null when it is more than `max` |
| `distance-m` | `lat1`, `lng1`, `lat2`, `lng2` in degrees | `value` in meters, and `tolerance`: the largest allowed difference |
| `parse-params` | `query` (its name), `parameters` (JSON Schema as in the model), `raw` (the query string without `?`) | the typed parameters; or the refusal: `error`, `errorCode`, `query`, `parameter` |
| `feel` | `expression`, `fields` (name to declared type: a word, where `any` has none, or a JSON Schema as in the model), `context` (name to value) | the result; or an error class, below |
| `feel-product` | `expression`, `fields`, `over` (name to a list of `data.values`), below | the list of results |
| `pm-commit-guard` | `stored` (the instance record, or null), `guard` (`kind` `event` with `position`; or `timer` with `position`, `timer`, `armingId`) | whether the guarded update applies |
| `mapping` | `mapping` (0005), `event`: the data of the handled event; `data.fields` has the declared types | the list of `[field, value]` in the author's order; or MAPPING_SYNTAX or a FEEL class |
| `model-gates` | `example` (a folder of `examples/`), `edits`: `file`, `from`, `to`, where `from` occurs once, or is null for a new file with the text `to`, and both are null for a file to remove; `strict`: with `--strict`; `options`: the `options` of `esdmgen.yaml` | `value` `generated` and, where there must be one, `warning`; or `error`. Both have the whole code of the rule; `names`: texts the same line holds |
| `door-value` | `schema` of a command, `value` that came from outside (R10-3, R10-10) | `value` as it goes to the command, or INVALID_INPUT with the `path` of the first issue |
| `open-value` | `value` of an open field of a command (R9-12) | `value` `kept`, or INVALID_INPUT |
| `classify` | one failure in neutral words, below | `transient`, `misconfigured`, `final` or `counted` |
| `check-payload` | `payload`; `data.schema` is its JSON Schema | `value` `accepted`, or SCHEMA_MISMATCH with the `path` |
| `signature` | `kind`, `secret`, `body` (the raw text), `header` (null: not sent) | whether the call is let in |
| `window` | `start` (the saved cursor or null), `steps`: `{"admit": p}` or `{"done": p}` | the cursor that may be saved after each step |
| `pm-step` | `manager`, `record` (section 7, or null), `trigger`: `event`, or `timer` with `armingId` | the new record, or null when the trigger is ignored |
| `pm-sequence` | `manager`, `triggers`: `event` (a name in `data.events`), `instance`, `at`; or `timer`, `instance`, `armingId`; below | `applied`, one per trigger, and `records` |
| `pm-schedule` | `seed` | `steps`, `records`, `sent`, `skipped`, below |
| `state-machine` | `model` (a name in `data.models`), `aggregate`, `history` and `command` (names in `data.events` and `data.commands`), below | the `event` type and the `state` after it; or the `error` code and its `message` |
| `boundary-check` | `model` (a name in `data.models`), `stored` events, the event to `append`, `bound`: `boundary` and `keys` of the instance its command is bound to, if any, `allowed`: the rules its command names in `allowed-while-broken` (R10-2b), if any | a list of `boundary`, `keys`, `breaks`, by boundary and then by the text of the keys |
| `boundary-log` | `model`, `appends` (names in `data.events`) | per append the list of keys it breaks |
| `error-envelope` | the refusal: `errorCode` and the values of its text | `status` and the whole `body` |
| `runner-normalize` | `endpoint`, `sorted`, `captures`, `body` | the normalized body |
| `runner-compare` | `golden`, `got`, `target`; `data.registry` | `passed` and the list of `divergences` |
| `runner-capture` | `captures`, `step`, `answer` | the captures after the step |
| `list` | `query`, `rows` (a name in `data`), `request` (the query string) | `ids`, `total` and, where the query has them, `facets`; or the refusal |
| `list-product` | `query`, `filter`, below | `total`, `ids` |
| `search-cases` | as `list` | as `list`, and `hits`, one per item |
| `search` | `query`, `words`, `filter`, below | `total`, `ids`, `matchedIn` and, where the query has them, `facets` |

`model-gates`: run `generate` with `--skip-lint` on a copy of the example after the edits. `generated`: exit 0 and the app is
written. `error`: exit 1 and nothing is written. The expected finding is one line of the output of the form
`error <code>: <document>: <text>` or `warning <code>: <document>: <text>` (0002, *Codes*), such as `error 0007 E2: ...`, and that
line holds all of `names`; its other words are free, and other findings may stand next to it. White space before the line and
colours do not count. A case without a code does not look at the output. A generator whose config has another form writes
`options` in its own.

`classify`: the test builds the error its own driver throws for the description.

| `source` | Fields |
|---|---|
| `postgresql` | `sqlstate` |
| `mongodb` | `code`, `labels` |
| `pool` | `store`: no free connection of the pool of that store in time, as the driver or pool of the generator reports it |
| `eventsourcingdb` | `status` and `body` of the answer; with `code`, the body is an `error` item with the code `https://docs.eventsourcingdb.io/errors/<code>`, then `end` |
| `transport` | `failure` of a call to the event store after the boot: `connection-refused`, `connection-reset`, `broken-pipe`, `closed-by-peer`, `body-ends-early`, `timeout`, `tls-closed-by-peer`, `malformed-http`, `tls-handshake`, `tls-certificate`, `tls-version` |
| `app` | `errorCode` of a refusal of the family |
| `handler` | `message` of an error the app does not know |
| `wrapped` | `root` with `links` plain errors around it, each the cause of the next |

A generator has the PostgreSQL cases, with `pool-postgresql`, for its PostgreSQL target and the EventSourcingDB cases for the other one.

`list` and `search-cases`: the ids stand for the items. `hits` are compared as a whole.

### The hash chain

`hash-chain` is for the PostgreSQL target and needs a real PostgreSQL. The cases are one chain: the runner stores them in the
order of the file into an empty table, and every event links to the one before it.

- Use the SQL of the store that computes the hash. Where id and time come from the database, the test gives them, for example
  with `OVERRIDING SYSTEM VALUE`. A copy of the formula in the test proves nothing.
- `data` goes through the encoder of the store, so `250.0` is stored as 250. A gap in the ids (4, then 7) is there on purpose.
- The time zone of the connection is free: the hash has the time in UTC.

What is hashed for the first case, as one line of text (the line break is only here):

```
["0000000000000000000000000000000000000000000000000000000000000000", 1, "/company/c1", "directory.company.listed",
 "https://esdm-extensions.io/directory", "corr-1", null, {"id": "c1", "name": "Acme"}, "2026-01-01T00:00:00.000000Z"]
```

### The search suite

`search.json` is a product, kept small by its form. `data.rows` are the rows of the read store (examples/0009), and
`data.tunedFields` says how the rows of the tuned read model differ. A request is a case (`query`, `words`, `filter`) with
one order of `data.orders[query]` and one page of `data.pages[query]`, joined with `&` where they are not empty. All of them
are 2752 requests: `V.search`, tier `full`. `data.sample` lists 44 of them as `{case, order, page}`, the last two as places
in those lists: `V.search-sample`, tier `core`. The expected answer of a request follows from its case:

- `total` and `facets` are the ones of the case, on every page;
- `ids[order]` is the whole order; the items are its part for `page` (default 1) and `pageSize` (default 15);
- `hits` are there when the request has `near` or its words are not empty after splitting (`q=%21%21` has none). Each item
  has one, with `matchedIn` by its id;
- `distance` of a hit is `data.distances[<value of near>][<id>]`, when the request has `near`.

### The product suites

`feel-product`, `list-product`, `boundary-log` and `pm-sequence` are too large for every test run. `V.<suite>` asks all of it
(tier `full`), `V.<suite>-sample` the part that `data.sample` lists (tier `core`).

- `feel-product`: the context of a result gives each name of `over` one value of its list. The names run like nested loops in
  the order of `over`, the last one fastest; the results are in that order, the first at place 0. `data.sample` has
  `{case, place}`.
- `list-product`: `data.rows` are the rows of the read store of the model in `data.models` (as in `boundary-check`). A request
  is the filter of a case with one of `data.orders` and one of `data.pages`, joined with `&` where they are not empty.
  `ids[order]` is the whole order; the items are its part for `page` (default 1) and `pageSize` (default 10); `total` is the
  same on every page. `data.sample` has `{case, order, page}`, the last two as places in those lists.
- `boundary-log`: every sequence of four appends to an empty log. An append with an empty list is stored, another one is not.
  `data.sample` has case ids.
- `pm-sequence`: the event `at` n has id "n", position n, time `2026-01-01T00:00:<n in two digits>.000Z`, the type and data of
  `data.events[<manager>][<event>]`, and the instance as `id` in its data. Arming ids are those
  of R11-3. A trigger is applied when the step gives a record. The commands of a step go to the end of
  the outbox that is there, also when a retired instance starts again. `records` are in the order `i1`, `i2`, without an
  instance that never started. `data.sample` has case ids.

`state-machine`: the events of `history` are folded from no events, then the command is decided; the id of the instance is
`i1`. `data.events` and `data.commands` are by model; `library-open` takes those of `library`. `state` is null for an aggregate
without a state machine.

A generator that compiles FEEL in more than one place (guards, mappings, process managers, invariants, queries) runs `feel`
and `feel-product` through each of them, as far as the form is allowed there.

### The fault tests

The live tests of 0006 section 5 (`P0006-5.faults-of-...`) run loan-watch under faults that a seed draws. `pm-schedule` proves
that every generator draws the same.

**The random generator.** One whole number x, at first the seed (1 to 2147483646). Each draw sets x = x * 48271 mod 2147483647
(the product fits a 64-bit integer and a double) and `pick(n)` is x mod n. The first 10 draws are thrown away.

**The steps.** A schedule has 16 steps, `at` 1 to 16. Each step draws four numbers, always all four and in this order:

1. `pick(2)`: the instance, `i1` or `i2`;
2. `pick(10)`: the event, the place in `opened`, `opened-due`, `renewed`, `renewed-due`, `renewed-due`, `held`, `reminded`,
   `overdue`, `overdue`, `returned`;
3. `pick(8)`: the fault, the place in the table below;
4. k = `pick(10)`: for `kill`, `after` is k mod 5; for `halt`, `repair` is `retry` when k is even and `skip` when it is odd;
   otherwise unused.

The event of a step is built as in `pm-sequence`, from `data.events[<event>]`.

**A step without its fault.** The instance takes the event. Then its due timers fire and its commands are sent until it is
idle: no due timer, an empty outbox and no parked event. Due times are in 2020 or in 2099, so the clock of the test does not
matter. A step sends at most one command. This gives the `expect` of `pm-schedule`: `records` at the end, `sent` with every
command in order, and `skipped` with the ids of the commands that a step with `halt` and `skip` would have sent.

**A step with its fault.** The test gives the event to the process engine on a real read store and calls the tick until the
instance is idle. Its receiver keeps the command ids it has seen: the first receipt of an id takes effect, a later one answers
the same and has none.

| Fault | What the test does |
|---|---|
| `none` | nothing |
| `again` | gives the event twice |
| `older` | gives the event of step `at` / 2 (rounded down) once more before this one; nothing in step 1 |
| `rival` | two engines on the same read store do the whole step at once |
| `kill` | after `after` writes to the read store in this step, the engine is gone: its next write does not happen, and neither does anything after it. A new engine gets the event again. A step with fewer writes has no kill |
| `lost-send` | the first command of the step fails with a transient error before it takes effect |
| `lost-answer` | the first command of the step takes effect, then its send fails with a transient error |
| `halt` | every send of the step fails with an error that counts. After the third, the instance is halted. The test gives the event again and ticks: the stored halt stays as it was. Then `ops retry-instance` or `ops skip-instance` with the id of the command, with a receiver that works again, until the instance is idle. A step without a command has no halt |

How an engine is killed is free: a store wrapped by the test, a hook, or a fail point of MongoDB. So is the pause before a
command is sent again, which a test may make short.

`parse-params`: every accepted parameter is declared in the case. The `page` and `pageSize` that a list query has without
declaring them are added before this function, so they are not part of the suite.

`pm-commit-guard`: the guard is a store filter. Run it against MongoDB (store `stored`, commit a step, look at the
outcome), or against the in-memory store of the generator if its own tests hold that store to MongoDB's behaviour. An
absent field and a null field are two different inputs.

FEEL error classes (a generator maps its own error to the class in its runner):

| Class | Meaning |
|---|---|
| `FEEL_SYNTAX` | the text does not parse |
| `FEEL_UNKNOWN_FIELD` | a name that is neither a field in scope nor a quantifier variable, a property an object does not declare, a path on something that is no object |
| `FEEL_ARITY` | a function with the wrong number of arguments |
| `FEEL_ARITHMETIC_TYPE` | arithmetic on a text or boolean field or literal, also a duration on a text without a date format |
| `FEEL_TYPE` | every other finding on types of 0002 (E3) |
| `FEEL_ZERO_DIVISOR` | a division by a literal zero |
| `FEEL_DURATION` | a duration in months or years, or of a field |
| `FEEL_DATE` | a `date()` of a literal day that does not exist |

A null result of a predicate is false there (0002), so a case whose whole expression is a predicate that gives null expects
`false`: an order with a null operand, a comparison between two types, and the `not(...)` of either.

## The runner

Each generator has one runner, with the marker `blueprint-test: V.<suite>` above the test of each suite. The runner

1. lists every `*.json` file of this folder and fails on a suite it has no function for (so a new file cannot go
   unnoticed), and on a suite it expects and does not find;
2. fails on a top-level field other than `suite`, `function`, `description`, `data`, `cases`, on a case field other than `id`,
   `input`, `expect`, and on a field of `input` or `expect` that the table above does not name for the suite;
3. fails on a file without cases;
4. calls the function the generated app runs, not a copy of it;
5. compares by JSON value: 1 and 1.0 are equal, 1 and "1" are not. Only `tolerance` allows a difference;
6. names the suite and the case id in a failure, and goes on to the next case.

A generator that cannot read this folder in its build keeps a byte-equal copy. The copy is never edited.
