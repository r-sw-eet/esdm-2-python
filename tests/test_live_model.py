"""What the elements of a model mean in the app: lifecycles, rows, reactions, scenarios and FEEL in every place."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from functools import partial
from itertools import chain

import pytest
import yaml
from family_app import EXAMPLES, VECTORS, app_env, family_app, write_files
from live import both, live_app
from models import STRING, aggregate, at, command, event, model_of, policy, process_manager, read_model

from esdm2python.cli import main
from esdm2python.model import create_model, load_directory
from esdm2python.names import snake


def lifecycles(folder, renamed: dict | None = None) -> dict[str, str]:
    (folder / "model.esdm.yaml").write_text(model_of(
        aggregate("task", {"title": STRING}),
        event("task", "task-added", {"title": STRING}),
        event("task", "task-renamed", {"title": STRING}, renamed),
        event("task", "task-deleted"),
        command("task", "add-task", "task-added", {"title": STRING}),
        command("task", "rename-task", "task-renamed", {"title": STRING}),
        command("task", "delete-task", "task-deleted")))
    (task,) = create_model(load_directory(folder)).aggregates()
    return {e.name: e.lifecycle.value for e in (*task.commands, *task.events)}


# blueprint-test: R7-1.event-has-the-lifecycle-of-its-command
def test_an_event_has_the_lifecycle_of_its_command_and_its_own_annotation_wins(tmp_path):
    plain = {"add-task": "create", "rename-task": "mutate", "delete-task": "delete",
             "task-added": "create", "task-renamed": "mutate", "task-deleted": "delete"}
    assert lifecycles(tmp_path) == plain
    assert lifecycles(tmp_path, {"lifecycle": "delete"}) == {**plain, "task-renamed": "delete"}


ACCOUNTS = {"domain": "accounts", "boundedContext": "identity"}
MORE_ROWS = "\n---\n".join(json.dumps(doc) for doc in (
    {"apiVersion": "schema.esdm.io/core/v1", "kind": "event", "name": "renamed", "scope": {**ACCOUNTS, "aggregate": "user"},
     "data": {"type": "object", "properties": {"id": STRING, "name": STRING}, "required": ["id", "name"]}},
    {"apiVersion": "schema.esdm.io/core/v1", "kind": "command", "name": "rename-user", "scope": {**ACCOUNTS, "aggregate": "user"},
     "data": {"type": "object", "properties": {"id": STRING, "name": STRING}, "required": ["id", "name"]}, "publishes": ["renamed"]},
    {"apiVersion": "schema.esdm.io/core/v1", "kind": "read-model", "name": "removals", "scope": ACCOUNTS, "paradigm": "tabular",
     "schema": {"type": "object", "properties": {"id": STRING, "email": STRING}, "required": ["id", "email"]},
     "projections": [{"boundedContext": "identity", "aggregate": "user", "event": "removed", "rule": "Insert a row with id and email."}]},
    {"apiVersion": "schema.esdm.io/core/v1", "kind": "read-model", "name": "names", "scope": ACCOUNTS, "paradigm": "tabular",
     "schema": {"type": "object", "properties": {"id": STRING, "name": STRING}, "required": ["id", "name"]},
     "projections": [{"boundedContext": "identity", "aggregate": "user", "event": name, "rule": "Keep the row."} for name in ("renamed", "registered")]}))
LIST_USERS = "---\napiVersion: schema.esdm.io/core/v1\nkind: query\nname: list-users\n"


# blueprint-test: R7-1.rows-follow-anchor-and-delete
@both
def test_the_first_create_inserts_and_a_delete_event_removes_unless_it_is_the_anchor(target):
    edit = {"file": "model/users.esdm.yaml", "from": LIST_USERS, "to": f"---\n{MORE_ROWS}\n{LIST_USERS}"}
    with live_app(target, "0007-dynamic-consistency-boundary", edits=[edit], events=False) as app:
        got = app.ask("""
boot()
rows = lambda name: list(coll(name).find().sort("id"))
seen = []
given = [("registered", {"id": "u1", "email": "a@x", "name": "A", "status": "active"}), ("renamed", {"id": "u1", "name": "B"}),
         ("renamed", {"id": "u2", "name": "C"}), ("removed", {"id": "u1", "email": "a@x", "status": "removed"})]
for i, (name, data) in enumerate(given):
    event = store_event("accounts.user." + name, "/user/" + data["id"], data, i + 1)
    for s in subscriptions():
        if event.type in s.types:
            s.handle(event)
    seen.append([[r["id"] for r in rows("rm_users")], [r["id"] for r in rows("rm_removals")], [[r["id"], r["name"]] for r in rows("rm_names")]])
return seen
""")
    assert got == [[["u1"], [], [["u1", "A"]]], [["u1"], [], [["u1", "B"]]], [["u1"], [], [["u1", "B"]]], [[], ["u1"], [["u1", "B"]]]]


# blueprint-test: R7-2.default-source-is-the-domain
@both
def test_the_source_of_an_event_is_the_domain(target):
    with live_app(target, "0008-query-parameters") as app:
        got = app.ask("""
boot()
started()
answer = post("/listing/list-company", input)
return [answer.status, [[e["type"], e["source"]] for e in events()]]
""", {"id": "a", "slug": "a", "name": "A", "city": "Olda", "district": "ML", "branchCodes": ["25"], "listedOn": "2026-01-01"})
    assert got == [200, [["directory.company.listed", "https://esdm-extensions.io/directory"]]]


# blueprint-test: R7-3.clock-texts
@both
def test_today_and_now_are_utc_texts(target):
    # 12:30 UTC is the next day there; the entry's moment is the afternoon of the same one
    with live_app(target, events=False) as app:
        got = app.ask("""
import datetime
import os
import time
from shared import feel
assert time.tzname[0] == "UTC", time.tzname  # Django sets the zone of the process
real = datetime.datetime
def clocks(text):
    class Standing(real):
        @classmethod
        def now(cls, tz=None):
            return real.fromisoformat(text).astimezone(tz)
    feel.datetime = type("Standing", (), {"datetime": Standing, "timezone": datetime.timezone})
    return [feel.today(), feel.now()]
os.environ["TZ"] = "Pacific/Auckland"
time.tzset()
return {"zone": real.fromisoformat("2026-03-01T04:05:06.070Z").astimezone().hour,
        "clocks": [clocks(text) for text in ("2026-03-01T04:05:06.070Z", "2026-03-01T12:30:00.000Z")]}
""")
    assert got == {"zone": 17, "clocks": [["2026-03-01", "2026-03-01T04:05:06.070Z"], ["2026-03-01", "2026-03-01T12:30:00.000Z"]]}


# blueprint-test: P0001.transition-events-set-the-state
@both
def test_every_transition_event_sets_the_state(target):
    with live_app(target, events=False) as app:
        got = app.ask("""
from circulation.aggregates import loan
every = [DomainEvent("library.loan." + name, {"id": "l1"}) for name in ("loan-opened", "loan-renewed", "loan-overdue", "loan-returned")]
return [loan.fold("l1", every[:n + 1]).status for n in range(4)]
""")
    assert got == ["on-loan", "on-loan", "overdue", "returned"]


MEMBERS = "model/members.esdm.yaml"
FEE_MAPPING = """metadata:
  annotations:
    esdm-extensions.io/mapping: '{ id: readerId, reason: "unpaid fee" }'
"""
BLOCK_REASON = """    reason: { type: string }
  required: [id, reason]
publishes:
  - reader-blocked"""


# blueprint-test: P0005.default-mapping-changes-nothing
@both
@pytest.mark.parametrize("mapping", ["", FEE_MAPPING.replace('readerId, reason: "unpaid fee"', "id")], ids=["none", "the same names"])
def test_without_a_mapping_the_command_takes_the_fields_of_the_same_name(target, mapping):
    edits = [{"file": MEMBERS, "from": FEE_MAPPING, "to": mapping},
             {"file": MEMBERS, "from": BLOCK_REASON, "to": BLOCK_REASON.replace("{ type: string }", '{ type: string, default: "unpaid fee" }')}]
    with live_app(target, edits=edits) as app:
        got = app.ask("""
import policies
boot()
started()
append("library.reader.reader-registered", "/reader/f1", {"id": "f1", "name": "R", "email": "r@x"})
append("library.reader.card-issued", "/reader/f1", {"id": "f1"})
policies.on_block_on_fee(store_event("library.fine.fine-charged", "/fine/f1", {"id": "f1", "loanId": "l1", "readerId": "r1", "amount": 200, "status": "open"}, 1))
return [[e["subject"], e["data"]["id"], e["data"]["reason"]] for e in events("library.reader.reader-blocked")]
""")
    assert got == [["/reader/f1", "f1", "unpaid fee"]]


# blueprint-test: P0005.mapped-identity-is-the-target
@both
def test_a_mapped_identity_is_the_target_of_the_command(target):
    with live_app(target) as app:
        got = app.ask("""
boot()
started()
append("library.reader.reader-registered", "/reader/r1", {"id": "r1", "name": "R", "email": "r@x"})
append("library.reader.card-issued", "/reader/r1", {"id": "r1"})
sent = on_command(lambda name, data: None)
follow("policy_block_on_fee_1")
for one in ("f1", "f2"):
    append("library.fine.fine-charged", "/fine/" + one, {"id": one, "loanId": "l", "readerId": "r1", "amount": 1})
settled("policy_block_on_fee_1")
return {"targets": [data["id"] for _, data, _ in sent],
        "blocked": [[e["subject"], e["data"]["id"], e["data"]["reason"]] for e in events("library.reader.reader-blocked")]}
""")
    assert got == {"targets": ["r1", "r1"], "blocked": [["/reader/r1", "r1", "unpaid fee"]]}


# blueprint-test: P1001-2.row-key-is-the-declared-field
@both
def test_the_key_of_a_row_is_the_declared_field(target):
    number = {"invoiceNumber": STRING}
    model = model_of(
        aggregate("invoice", number), event("invoice", "invoice-raised", number), event("invoice", "invoice-printed"),
        command("invoice", "raise-invoice", "invoice-raised", number), command("invoice", "print-invoice", "invoice-printed"),
        read_model("invoices", number, [at("invoice", event="invoice-raised", rule="Insert a row.")]))
    with live_app(target, model=model, events=False) as app:
        got = app.ask("""
boot()
ensure("invoices_1")
(invoices,) = subscriptions()
rows = lambda: [r["invoiceNumber"] for r in coll("rm_invoices").find()]
invoices.handle(store_event("lab.invoice.invoice-raised", "/invoice/i1", {"id": "i1", "invoiceNumber": "R-7"}, 1))
first = rows()
invoices.handle(store_event("lab.invoice.invoice-printed", "/invoice/i1", {"id": "i1"}, 2))
return {"first": first, "second": rows(), "taken": sorted(invoices.types)}
""")
    assert got == {"first": ["R-7"], "second": ["R-7"], "taken": ["lab.invoice.invoice-raised"]}


# blueprint-test: P1001-5.model-scenarios-hold
@both
@pytest.mark.parametrize("example", ["orders", "todo", "manufacturing"])
def test_every_scenario_holds(target, example, tmp_path):
    documents = [doc for file in (EXAMPLES[1] / example / "model").rglob("*.yaml") for doc in yaml.safe_load_all(file.read_text())]
    scenarios = [scenario["name"] for doc in documents if doc["kind"] == "feature" for scenario in doc["scenarios"]]
    write_files(tmp_path, family_app(example, target))
    out = subprocess.run([sys.executable, "-m", "pytest", "-v", "-p", "no:cacheprovider"], cwd=tmp_path, env=app_env(), capture_output=True, text=True)
    passed = re.findall(r"::(test_\w+) PASSED", out.stdout)
    assert out.returncode == 0, out.stdout
    assert scenarios and [s for s in scenarios if f"test_{snake(s)}" not in passed] == []


# blueprint-test: P1002-7.policy-without-read-models-has-a-cursor
@both
def test_a_policy_has_a_cursor_in_a_model_without_a_read_model(target):
    model = model_of(
        aggregate("task"), event("task", "task-added"), command("task", "add-task", "task-added"),
        aggregate("note"), event("note", "note-written"), command("note", "create-note", "note-written"),
        policy("note-on-task", at("task", event="task-added"), at("note", command="create-note"), {"mapping": "{ id: id }"}))
    with live_app(target, model=model) as app:
        got = app.ask("""
boot()
append("lab.task.task-added", "/task/t0", {"id": "t0"})
started()
sid = "policy_note_on_task_1"
before, head = position(sid), store.head()
follow(sid)
append("lab.task.task-added", "/task/t1", {"id": "t1"})
notes = lambda: events("lab.note.note-written")
until(notes)
settled(sid)
return {"ids": [s.id for s in subscriptions()], "at end": before == head, "moved": position(sid) > head,
        "notes": [e["causation"].split(":")[0] for e in notes()], "listed": [s["id"] for s in ops("status").answer["subscriptions"]]}
""")
    sid = "policy_note_on_task_1"
    assert got == {"ids": [sid], "at end": True, "moved": True, "notes": [sid], "listed": [sid]}


CASES = {case["id"]: case for case in json.loads((VECTORS / "feel.json").read_text())["cases"]}


class OpenEnd:
    """A case of the FEEL vectors with field names of its own, written for each place of a model."""

    def __init__(self, number: int, name: str) -> None:
        self.input, self.name, self.number = CASES[name]["input"], name, number
        self.value = CASES[name]["expect"]["value"]
        self.types = {self.field(f): {} if kind == "any" else {"type": kind} for f, kind in self.input["fields"].items()}
        # no event states a null for a field of another type, and an absent one is null
        self.data = {self.field(f): value for f, value in self.input["context"].items() if value is not None}
        self.predicate = isinstance(self.value, bool)
        self.holds = self.value if self.predicate else True

    def field(self, name: str) -> str:
        return f"f{self.number}{name}"

    def under(self, root: str) -> str:
        return re.sub(r'"[^"]*"|\b[a-z]+\b', lambda m: root + self.field(m[0]) if m[0] in self.input["fields"] else m[0], self.input["expression"])

    def asked(self, root: str) -> str:
        """True where the case holds: the place can only answer true or false."""
        return self.under(root) if self.predicate else f"({self.under(root)}) = {json.dumps(self.value)}"


OPEN_ENDS = [OpenEnd(n, name) for n, name in enumerate((
    "null-plus", "count-of-null", "null-not-equals-number", "null-equals-null-field", "text-not-equal-number", "false-before-true",
    "date-time-plus-days", "date-stays-a-date", "sum-of-three-tenths"))]
FIELDS = dict(chain.from_iterable(c.types.items() for c in OPEN_ENDS))


def feel_model(guard=(), mapping=(), invariant=(), rule=(), end=()) -> str:
    def values(given):
        return {f"v{n}": {} for n in range(len(given))}

    added = at("probe", event="probe-added")
    manager = partial(process_manager, state={"done": {**STRING, "default": ""}, **FIELDS, **values(rule)}, on=added)
    def assigned(pairs):
        return "{ set: { " + ", ".join(f"{name}: {text}" for name, text in pairs) + " } }"

    documents = [aggregate("probe", FIELDS), event("probe", "probe-added", FIELDS), command("probe", "add-probe", "probe-added", FIELDS)]
    for n in range(len(guard)):
        documents += [event("probe", f"probe-checked{n}"), command("probe", f"check-probe{n}", f"probe-checked{n}")]
    if guard:
        documents.append({"apiVersion": "schema.esdm.io/state-machine/v1", "kind": "state-machine", "name": "probe-lifecycle",
                          "scope": {"domain": "lab", "boundedContext": "work", "aggregate": "probe"}, "initial": "open", "states": [{"name": "open"}],
                          "transitions": [{"on": "probe-added", "to": "open"}],
                          "admits": [{"command": f"check-probe{n}", "from": ["open"], "when": when} for n, when in enumerate(guard)]})
    if mapping:
        pairs = ", ".join(["id: id", *(f"v{n}: {text}" for n, text in enumerate(mapping))])
        documents += [aggregate("copy", values(mapping)), event("copy", "copy-added", values(mapping)),
                      command("copy", "add-copy", "copy-added", values(mapping)),
                      policy("copy-probe", added, at("copy", command="add-copy"), {"mapping": "{ " + pairs + " }"})]
    for n, text in enumerate(invariant):
        documents.append({"apiVersion": "schema.esdm.io/core/v1", "kind": "dynamic-consistency-boundary", "name": f"limit{n}",
                          "metadata": {"annotations": {"esdm-extensions.io/lang": "feel"}}, "scope": {"domain": "lab", "boundedContext": "work"},
                          "identifiedBy": [{"name": "probe", "source": "command-payload", "field": "id"}],
                          "consults": [at("probe", event="probe-added", criteria="event.id = probe")],
                          "invariants": [{"name": f"holds{n}", "rule": text}]})
    if rule:
        documents.append(manager("values", rule=assigned((f"v{n}", text) for n, text in enumerate(rule)), ends='state.done != ""'))
    documents += [manager(f"end{n}", rule=assigned((f, f"event.{f}") for f in FIELDS), ends=text) for n, text in enumerate(end)]
    return model_of(*documents, read_model("probes", {"id": STRING}, [at("probe", event="probe-added", rule="Insert a row.")]))


# blueprint-test: R7-15.open-ends-hold-in-every-path
@both
def test_the_open_ends_of_feel_are_the_same_in_every_place(target):
    model = feel_model(
        guard=[c.asked("") for c in OPEN_ENDS], mapping=[c.under("") for c in OPEN_ENDS],
        # the fields of the one event stand in the condition of a filter
        invariant=[f"count(events[{c.asked('data.')}]) = 1" for c in OPEN_ENDS],
        rule=[c.under("event.") for c in OPEN_ENDS], end=[c.asked("state.") for c in OPEN_ENDS])
    with live_app(target, model=model, events=False) as app:
        got = app.ask("""
import policies
from shared import boundaries
from shared.errors import GuardViolation
from shared.process_manager import on_event
from work.aggregates import probe
sent = record_commands()
data, count = {"id": "p1", **input["data"]}, range(input["count"])
def holds(refusal, call):
    try:
        call()
        return True
    except refusal:
        return False
state = probe.fold("p1", [DomainEvent("lab.probe.probe-added", data)])
guard = [holds(GuardViolation, lambda: getattr(probe, f"decide_check_probe{n}")(state, {"id": "p1"})) for n in count]
policies.on_copy_probe(store_event("lab.probe.probe-added", "/probe/p1", data, 1))
item = ("lab.probe.probe-added", data)
invariant = [boundaries.check(boundaries.bound(f"limit{n}", {"probe": "p1"}), [], [item]) is None for n in count]
managers = {m.definition.name: m.definition for m in readiness.PROCESS_MANAGERS}
def step(name):
    event = {"id": "1", "position": 1, "type": "lab.probe.probe-added", "time": "2026-01-01T00:00:00.000Z", "data": data}
    return on_event(managers[name], None, event).record
values = step("values")["state"]
return {"guard": guard, "mapping": [sent[0][1].get(f"v{n}") for n in count], "invariant": invariant,
        "rule": [values.get(f"v{n}") for n in count], "end": [step(f"end{n}")["retired"] for n in count]}
""", {"count": len(OPEN_ENDS), "data": dict(chain.from_iterable(c.data.items() for c in OPEN_ENDS))})
    def named(values):
        return {c.name: value for c, value in zip(OPEN_ENDS, values, strict=True)}
    # a mapping and a rule give the value itself; where an order or comparison gives null, the value is null
    def as_value(values):
        return named([v or False if c.predicate else v for c, v in zip(OPEN_ENDS, values, strict=True)])
    holds, given = named([c.holds for c in OPEN_ENDS]), named([c.value for c in OPEN_ENDS])
    assert {"guard": named(got["guard"]), "mapping": as_value(got["mapping"]), "invariant": named(got["invariant"]), "rule": as_value(got["rule"]),
            "end": named(got["end"])} == {"guard": holds, "mapping": given, "invariant": holds, "rule": given, "end": holds}


# blueprint-test: R7-15.open-ends-hold-in-every-path
@pytest.mark.parametrize("target", ["django-eventsourcingdb", "django-eventsourcing-postgres"])
def test_not_in_capital_letters_is_refused_in_every_place(target, tmp_path, capsys):
    flag = next(iter(OPEN_ENDS[5].types))
    for word in ("not", "NOT"):
        places = {"guard": f"{word}({flag})", "mapping": f"{word}({flag})", "invariant": f"{word}(count(events) = 2)",
                  "rule": f"{word}(event.{flag})", "end": f"{word}(state.{flag})"}
        for place, text in places.items():
            folder = tmp_path / f"{word}-{place}"
            (folder / "model").mkdir(parents=True)
            (folder / "model" / "model.esdm.yaml").write_text(feel_model(**{place: [text]}))
            code = main(["generate", str(folder), "--out", str(folder / "out"), "--target", target, "--skip-lint"])
            said = "".join(capsys.readouterr())
            assert (code, (folder / "out").exists()) == ((0, True) if word == "not" else (1, False)), (place, text, said)


OPTIONAL = {"note": STRING, "size": {"type": "integer", "default": 7}, "extra": {}}
COPIED = {"note": STRING, "extra": {}}
ITEMS = model_of(
    aggregate("item", OPTIONAL), event("item", "item-added", OPTIONAL), command("item", "add-item", "item-added", OPTIONAL),
    event("item", "item-changed", OPTIONAL), command("item", "change-item", "item-changed", COPIED),
    aggregate("copy", COPIED), event("copy", "copy-added", COPIED), command("copy", "add-copy", "copy-added", COPIED),
    policy("copy-item", at("item", event="item-added"), at("copy", command="add-copy"), {"mapping": "{ id: id, note: note, extra: extra }"}),
    process_manager("copies", {"note": STRING}, at("item", event="item-added"),
                    '{ set: { note: event.note }, emit: { "add-copy": { id: event.id, note: state.note, extra: state.note } } }', 'state.note = "over"', [at("copy", command="add-copy")]),
    read_model("items", {"id": STRING, **OPTIONAL}, [at("item", event="item-added"), at("item", event="item-changed")], ["id"]))


# blueprint-test: R8-9.absent-optional-field-is-not-stated
@both
def test_an_absent_optional_field_changes_nothing_and_a_present_null_clears(target):
    with live_app(target, model=ITEMS, events=False) as app:
        got = app.ask("""
from work import projections
from work.aggregates import item
boot()
seen, stored = [], []
for i, (name, data) in enumerate([("added", {}), ("changed", {"note": "a", "size": 3, "extra": "x"}), ("changed", {}), ("changed", {"extra": None})]):
    data = {"id": "i1", **data}
    stored.append(DomainEvent("lab.item.item-" + name, data))
    projections.project_items(store_event("lab.item.item-" + name, "/item/i1", data, i + 1))
    row, state = coll("rm_items").find_one({"id": "i1"}), item.fold("i1", stored)
    seen.append([[row["note"], row["size"], row["extra"]], [state.note, state.size, state.extra]])
return seen
""")
    assert got == [[v, v] for v in ([None, 7, None], ["a", 3, "x"], ["a", 3, "x"], ["a", 3, None])]


# blueprint-test: R8-9.mapped-null-leaves-an-optional-field-out
@both
def test_a_mapping_that_gives_null_leaves_an_optional_field_out(target):
    with live_app(target, model=ITEMS, events=False) as app:
        got = app.ask("""
import policies
from shared.process_manager import on_event
sent = record_commands()
data = {"id": "i1", "extra": None}
policies.on_copy_item(store_event("lab.item.item-added", "/item/i1", data, 1))
event = {"id": "1", "position": 1, "type": "lab.item.item-added", "time": "2026-01-01T00:00:00.000Z", "data": data}
step = on_event(readiness.PROCESS_MANAGERS[0].definition, None, event)
return [sent[0][1], step.commands[0]["data"]]
""")
    assert got == [{"id": "i1", "extra": None}] * 2


# blueprint-test: R8-17.create-under-admits-is-accepted
@both
def test_a_create_under_admits_is_accepted_whatever_its_entry_says(target):
    edit = {"file": "model/fine.statemachine.yaml", "from": "admits:\n",
            "to": 'admits:\n  - { command: charge-fine, from: [paid], when: "amount > 1000000" }\n'}
    with live_app(target, edits=[edit]) as app:
        got = app.ask("""
boot()
started()
answer = post("/fines/charge-fine", {"loanId": "l1", "readerId": "r1", "amount": 200})
return [answer.status < 300, [e["type"] for e in events()]]
""")
    assert got == [True, ["library.fine.fine-charged"]]
