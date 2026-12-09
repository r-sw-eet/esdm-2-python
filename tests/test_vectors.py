"""The one runner of the shared vectors (blueprint/vectors/README.md, "The runner")."""

from __future__ import annotations

import itertools
import json
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs

import conformance_rules as c4
import pytest
import stores
from fault_schedule import PURE_RUN, feed_event, schedule
from family_app import ADAPTERS, BOTH, ESDB, FULL, POSTGRES, VECTORS, app_env, ask_app, ask_in, example_dir, family_app, ops_in, same, write_files

from esdm2python import boundaries, feel, mapping, queries
from esdm2python.lifecycle import Lifecycle
from esdm2python.runtime import feel as feel_runtime
from esdm2python.runtime import values

PAGE = ["error", "errorCode", "query", "parameter"]
# suite -> (fields of input, fields of expect beside `value`)
SHAPES: dict[str, tuple[list[str], list[str]]] = {
    "arming-id": (["manager", "instance", "timer", "trigger"], []),
    "boundary-check": (["model", "stored", "append", "bound", "allowed"], []),
    "boundary-log": (["model", "appends"], []),
    "causation-id": (["reactor", "eventId", "index"], []),
    "check-payload": (["payload"], ["error", "path"]),
    "classify": (["source", "sqlstate", "store", "code", "labels", "status", "body", "failure", "errorCode", "message",
                  "root", "links"], []),
    "delay": (["n"], []),
    "distance-m": (["lat1", "lng1", "lat2", "lng2"], ["tolerance"]),
    "door-value": (["schema", "value"], ["error", "path"]),
    "error-envelope": (["errorCode", "command", "state", "guard", "boundary", "invariant", "subject", "message",
                        "cause", "limit"], []),
    "feel": (["expression", "fields", "context"], ["error"]),
    "feel-product": (["expression", "fields", "over"], []),
    "hash-chain": (["id", "subject", "type", "source", "correlation", "causation", "data", "time"], []),
    "lifecycle": (["name", "annotation"], ["error"]),
    "list": (["query", "rows", "request"], PAGE),
    "list-product": (["query", "filter"], []),
    "mapping": (["mapping", "event"], ["error"]),
    "minted-id-v5": (["causation"], []),
    "model-gates": (["example", "edits", "strict", "options"], ["error", "warning", "names"]),
    "open-value": (["value"], ["error"]),
    "osa-distance": (["a", "b", "max"], []),
    "outbox-id": (["manager", "instance", "trigger", "index"], []),
    "parse-params": (["query", "parameters", "raw"], PAGE),
    "pm-commit-guard": (["stored", "guard"], []),
    "pm-schedule": (["seed"], []),
    "pm-sequence": (["manager", "triggers"], []),
    "pm-step": (["manager", "record", "trigger"], []),
    "runner-capture": (["captures", "step", "answer"], []),
    "runner-compare": (["golden", "got", "target"], []),
    "runner-normalize": (["endpoint", "sorted", "captures", "body"], []),
    "safe-id": (["id"], ["error"]),
    "search": (["query", "words", "filter"], []),
    "search-cases": (["query", "rows", "request"], PAGE),
    "signature": (["kind", "secret", "body", "header"], []),
    "sort-copy": (["text"], []),
    "state-machine": (["model", "aggregate", "history", "command"], ["error", "message"]),
    "stem": (["word"], []),
    "store-time": (["time"], []),
    "timer-due": (["from", "value", "unit"], []),
    "window": (["start", "steps"], []),
    "words": (["text"], []),
}
full = pytest.mark.skipif(not FULL, reason="the full tier is not asked for")


def load(name: str) -> dict:
    """A suite whose every field the table of the README names; anything else would go unchecked."""
    suite = json.loads((VECTORS / f"{name}.json").read_text())
    input_fields, expect_fields = SHAPES[name]
    bad = [f for f in suite if f not in ("suite", "function", "description", "data", "cases")]
    for case in suite["cases"]:
        bad += [f"{case['id']}: {f}" for f in case if f not in ("id", "input", "expect")]
        bad += [f"{case['id']}: input.{f}" for f in case["input"] if f not in input_fields]
        bad += [f"{case['id']}: expect.{f}" for f in case["expect"] if f not in ("value", *expect_fields)]
    assert bad == [], f"{name} has fields this runner does not know"
    assert suite["suite"] == name and suite["cases"], f"{name} has no cases"
    return suite


def report(suite: str, failures: list[str], asked: int) -> None:
    assert asked > 0, f"{suite}: nothing was asked"
    assert not failures, f"{len(failures)} of {asked} of {suite} failed:\n" + "\n".join(failures[:12])


def check(suite: dict, answer, cases: list[dict] | None = None) -> None:
    """Asks every case and tells each failure; the answer has the form of `expect`."""
    failures = []
    cases = suite["cases"] if cases is None else cases
    for case in cases:
        try:
            got = answer(case)
        except Exception as error:
            got = {"thrown": repr(error)}
        want = {key: value for key, value in case["expect"].items() if key != "tolerance"}
        tolerance = case["expect"].get("tolerance")
        near = tolerance is not None and "value" in got and abs(got["value"] - want["value"]) <= tolerance
        if not near and not same(got, want):
            failures.append(f"{suite['suite']}/{case['id']}: got {got}, want {want}")
    report(suite["suite"], failures, len(cases))


def check_all(suite: dict, answers: list, cases: list[dict] | None = None) -> None:
    """The answers of the app to all cases at once, in the form of `expect`."""
    cases = suite["cases"] if cases is None else cases
    assert len(answers) == len(cases)
    given = {case["id"]: answer for case, answer in zip(cases, answers)}
    check(suite, lambda case: given[case["id"]], cases)


def inputs_of(suite: dict) -> list[dict]:
    return [case["input"] for case in suite["cases"]]


def test_the_runner_has_a_function_for_every_vector_file_and_a_file_for_every_function():
    assert sorted(path.stem for path in VECTORS.glob("*.json")) == sorted(SHAPES)


FAMILY = Path(__file__).resolve().parents[2] / "esdm-extensions"


@pytest.mark.skipif(not (FAMILY / "blueprint" / "vectors").is_dir(), reason="the family repository is not beside this one")
@pytest.mark.parametrize(("ours", "theirs"), [("vectors", "blueprint/vectors"), ("examples", "examples")])
def test_the_copies_of_the_shared_files_are_byte_equal(ours, theirs):
    out = subprocess.run(["diff", "-r", VECTORS.parent / ours, FAMILY / theirs], capture_output=True, text=True).stdout
    # files only the family repository has (a README, an example no test uses) are no difference
    only = [f"Only in {FAMILY / theirs}: README.md", f"Only in {FAMILY / theirs}: 0001-state-machine",
            f"Only in {FAMILY / theirs}: 1003-console-contract"]
    assert [line for line in out.splitlines() if line not in only] == []


# --- FEEL ---

ERROR_CLASSES = {"takes a literal of the form": "FEEL_DURATION", "is no existing day": "FEEL_DATE", "argument, got": "FEEL_ARITY", "arguments, got": "FEEL_ARITY",
                 "unknown field": "FEEL_UNKNOWN_FIELD", "arithmetic on": "FEEL_ARITHMETIC_TYPE",
                 "literal zero": "FEEL_ZERO_DIVISOR",
                 **dict.fromkeys(("has no order", "do not compare", "compared with a date", "none of the declared",
                                  "not a boolean", "needs a"), "FEEL_TYPE")}


def error_class(text: str) -> str:
    return next((name for part, name in ERROR_CLASSES.items() if part in text), f'no class for "{text}"')


def under_state(node, bound: frozenset = frozenset()):
    """The same expression with its names read from `state`, as a process manager writes them."""
    if isinstance(node, (list, tuple)):
        return [under_state(item, bound) for item in node]
    if not isinstance(node, dict):
        return node
    if node["t"] == "id":
        return node if node["name"] in bound else {"t": "path", "target": {"t": "id", "name": "state"}, "property": node["name"]}
    own = {node["variable"]} if node["t"] == "quant" else {"item", *node["names"]} if node["t"] == "filter" else set()
    return {key: under_state(value, bound | own if key in ("predicate", "cond") else bound) for key, value in node.items()}


def names_of(node) -> set[str]:
    """Every name of the expression, the ones it binds itself too."""
    if isinstance(node, (list, tuple)):
        return {name for item in node for name in names_of(item)}
    if not isinstance(node, dict):
        return set()
    return ({node["name"]} if node["t"] == "id" else set()) | {name for value in node.values() for name in names_of(value)}


def is_predicate(node: dict) -> bool:
    return node["t"] in ("or", "and", "not", "in", "quant") or node["t"] == "bin" and node["op"] not in ("+", "-", "*", "/")


def evaluate(node: dict):
    """One expression through every place that compiles FEEL: the sites must agree, a predicate gives no null."""
    from esdm2python import process_managers

    def compiled(source: str):
        return eval(source, {"feel": feel_runtime})

    process = under_state(node)
    mapped = compiled("lambda data: " + feel.compile_to_python(node, lambda name: f"data.get({name!r})"))
    value = compiled(process_managers._fn(process, "state, event"))
    predicates = [
        compiled("lambda context: " + feel.compile_predicate(node, lambda name: f"context.get({name!r})")),
        compiled("lambda context: (" + process_managers._test(process, "state, event") + ")(context, {})"),
        compiled("lambda keys: (lambda events, keys: " + boundaries.compile_rule(node) + ")([], keys)"),
        compiled("lambda p: (lambda row, p: " + queries.compile_rule(node) + ")({}, p)"),
    ]

    def ask(context: dict):
        answer = mapped(context)
        assert same(value(context, {}), answer), "a process manager and a mapping disagree"
        everything = {name: context.get(name) for name in names_of(node)}
        for predicate in predicates:
            assert predicate(everything) is (answer is True), "a predicate site disagrees"
        return False if answer is None and is_predicate(node) else answer

    return ask


def feel_answer(expression: str, fields: dict):
    try:
        node = feel.parse(expression)
    except feel.FeelError:
        return {"error": "FEEL_SYNTAX"}
    errors = feel.check(node, types_of(fields))
    return {"error": error_class(errors[0])} if errors else evaluate(node)


def types_of(fields: dict) -> dict[str, feel.Type]:
    """Each field with its declared type: a word of JSON Schema, `any` for none, or the schema itself."""
    return {name: feel.schema_type(declared if isinstance(declared, dict) else {"type": declared})
            for name, declared in fields.items()}


def answered(answer, context: dict) -> dict:
    return answer if isinstance(answer, dict) else {"value": answer(context)}


# blueprint-test: V.feel
def test_feel():
    check(load("feel"), lambda case: answered(feel_answer(case["input"]["expression"], case["input"]["fields"]),
                                              case["input"]["context"]))


def feel_product(places) -> None:
    suite = load("feel-product")
    failures, asked = [], 0
    for case in suite["cases"]:
        wanted = places(case)
        if wanted is not None and not wanted:
            continue
        answer = feel_answer(case["input"]["expression"], case["input"]["fields"])
        over = case["input"]["over"]
        contexts = [dict(zip(over, values)) for values in itertools.product(*(suite["data"]["values"][n] for n in over.values()))]
        assert len(contexts) == len(case["expect"]["value"]), case["id"]
        for place in range(len(contexts)) if wanted is None else wanted:
            asked += 1
            try:
                got = answer(contexts[place]) if callable(answer) else answer
            except Exception as error:
                got = repr(error)
            if not same(got, case["expect"]["value"][place]):
                failures.append(f"{case['id']} at {place} {contexts[place]}: got {got!r}, want {case['expect']['value'][place]!r}")
    report("feel-product", failures, asked)


# blueprint-test: V.feel-product-sample
def test_feel_product_sample():
    sample = load("feel-product")["data"]["sample"]
    feel_product(lambda case: [place["place"] for place in sample if place["case"] == case["id"]])


# blueprint-test: V.feel-product
@full
def test_feel_product():
    feel_product(lambda case: None)


# blueprint-test: V.mapping
def test_mapping():
    suite = load("mapping")
    fields = suite["data"]["fields"]

    def answer(case: dict) -> dict:
        try:
            found = mapping.parse(case["input"]["mapping"])
        except feel.FeelError:
            return {"error": "MAPPING_SYNTAX"}
        errors = mapping.check(found, types_of(fields))
        if errors:
            return {"error": error_class(errors[0])}
        run = eval("lambda data: " + feel.compile_mapping(found.items(), {}, lambda name: f"data.get({name!r})"),
                   {"feel": feel_runtime})
        return {"value": [[key, value] for key, value in run(case["input"]["event"]).items()]}

    check(suite, answer)


# blueprint-test: V.door-value
def test_door_value():
    def answer(case: dict) -> dict:
        issues: list = []
        value = values.judge(case["input"]["schema"], case["input"]["value"], (), issues)
        return {"error": "INVALID_INPUT", "path": list(issues[0][0])} if issues else {"value": value}

    check(load("door-value"), answer)


# blueprint-test: V.open-value
def test_open_value():
    check(load("open-value"),
          lambda case: {"value": "kept"} if values.unkept(case["input"]["value"]) is None else {"error": "INVALID_INPUT"})


# blueprint-test: V.lifecycle
def test_lifecycle():
    def answer(case: dict) -> dict:
        try:
            return {"value": Lifecycle.from_name(case["input"]["name"], case["input"]["annotation"]).value}
        except ValueError as error:
            return {"error": "LIFECYCLE"} if "is not a valid lifecycle" in str(error) else {"thrown": str(error)}

    check(load("lifecycle"), answer)


# --- pure functions of the runtime, asked in the generated app ---

PURE = {
    "causation-id": ("from shared import reaction", "reaction.causation_id(i['reactor'], i['eventId'], i['index'])"),
    "minted-id-v5": ("from shared import reaction, write", "with_cause(i['causation'])"),
    "outbox-id": ("from shared import process_manager as pm", "pm.outbox_id(i['manager'], i['instance'], i['trigger'], i['index'])"),
    "arming-id": ("from shared import process_manager as pm", "pm.arming_id(i['manager'], i['instance'], i['timer'], i['trigger'])"),
    "timer-due": ("from shared import process_manager as pm", "pm.iso(pm.add(pm.parse(i['from']), i['value'], i['unit']))"),
    "words": ("from shared import query", "query.words(i['text'])"),
    "sort-copy": ("from shared import query", "query.sort_copy(i['text'])"),
    "stem": ("from shared import query", "query.stem(i['word'])"),
    "osa-distance": ("from shared import query",
                     "(lambda d: None if d > i['max'] else d)(query.osa_distance(i['a'], i['b'], i['max']))"),
    "distance-m": ("from shared import query", "query.distance_m(i['lat1'], i['lng1'], i['lat2'], i['lng2'])"),
    "delay": ("from shared import subscriptions", "subscriptions.delay(i['n']) * 1000"),
}


# blueprint-test: V.causation-id
# blueprint-test: V.minted-id-v5
# blueprint-test: V.outbox-id
# blueprint-test: V.timer-due
# blueprint-test: V.words
# blueprint-test: V.sort-copy
# blueprint-test: V.stem
# blueprint-test: V.osa-distance
# blueprint-test: V.distance-m
# blueprint-test: V.delay
# blueprint-test: V.arming-id
@pytest.mark.parametrize("name", PURE)
def test_pure(name):
    suite = load(name)
    imports, call = PURE[name]
    body = f"""{imports}
def with_cause(cause):
    with reaction.caused_by(cause):
        return write.minted_id()
answers = []
for i in input:
    answers.append({{"value": {call}}})
return answers"""
    for target in BOTH:
        check_all(suite, ask_app(family_app("library", target), body, inputs_of(suite)))


# blueprint-test: V.signature
def test_signature():
    suite = load("signature")
    body = """import os
from shared import external
answers = []
for i in input:
    os.environ["VECTOR_SECRET"] = i["secret"]
    answers.append({"value": external.signature_ok(i["kind"], "VECTOR_SECRET", i["header"], i["body"].encode())})
return answers"""
    check_all(suite, ask_app(family_app("0010-external-systems", BOTH[0]), body, inputs_of(suite)))


# blueprint-test: V.safe-id
def test_safe_id():
    suite = load("safe-id")
    body = """from shared import write
from shared.errors import DomainViolation
def ask(i):
    try:
        write.assert_safe_id(i["id"])
        return {"value": True}
    except DomainViolation as error:
        return {"error": error.details()["errorCode"]}
return [ask(i) for i in input]"""
    for target in BOTH:
        check_all(suite, ask_app(family_app("library", target), body, inputs_of(suite)))


# blueprint-test: V.window
def test_window():
    suite = load("window")
    body = """from shared.keyed import Window
answers = []
for i in input:
    window, open_, told = Window(i["start"]), {}, []
    for step in i["steps"]:
        if "admit" in step:
            open_[step["admit"]] = window.admit(step["admit"])
        else:
            window.done(open_[step["done"]])
        told.append(window.reached)
    answers.append({"value": told})
return answers"""
    check_all(suite, ask_app(family_app("library", BOTH[0]), body, inputs_of(suite)))


# blueprint-test: V.error-envelope
def test_error_envelope():
    suite = load("error-envelope")
    body = """import json
from django.test import RequestFactory
from shared import errors, write
def build(i):
    made = {
        "ILLEGAL_TRANSITION": lambda: errors.illegal_transition(i["command"], i["state"]),
        "GUARD_VIOLATION": lambda: errors.guard_violation(i["command"], i["guard"]),
        "INVARIANT_VIOLATION": lambda: errors.invariant_violation(i["command"], i["invariant"], i.get("boundary")),
        "SUBJECT_NOT_PRISTINE": lambda: errors.subject_not_pristine(i["subject"]),
        "CONCURRENCY_CONFLICT": lambda: errors.concurrency_conflict(i["command"], write.MUTATE_ATTEMPTS),
        "CONCURRENT_WRITE": lambda: errors.concurrent_write(i["command"], i["boundary"], write.BOUNDARY_ATTEMPTS),
        "INVALID_ID": lambda: errors.id_too_long(i["limit"]) if "limit" in i else errors.invalid_id(),
        "BODY_TOO_LARGE": lambda: errors.body_too_large(i["limit"]) if "limit" in i else errors.TooLarge(),
        "NOT_FOUND": errors.not_found,
        "UNAUTHORIZED": errors.unauthorized,
    }
    if i["errorCode"] is not None:
        return made[i["errorCode"]]()
    error = RuntimeError(i["message"])
    if "cause" in i:
        error.__cause__ = RuntimeError(i["cause"])
    return error
answers = []
for i in input:
    status, told = errors.to_http(build(i))
    # the same refusal through the handler every route of the app ends in
    response = errors.JsonErrors(None).process_exception(RequestFactory().get("/"), build(i))
    answers.append([{"value": {"status": status, "body": told}},
                    {"value": {"status": response.status_code, "body": json.loads(response.content)}}])
return answers"""
    for target in BOTH:
        answers = ask_app(family_app("library", target), body, inputs_of(suite))
        check_all(suite, [a[0] for a in answers])
        check_all(suite, [a[1] for a in answers])


# blueprint-test: V.check-payload
def test_check_payload():
    suite = load("check-payload")
    example = "0008-query-parameters"
    text = (VECTORS.parent / "examples" / example / "model" / "directory.esdm.yaml").read_text()
    renamed = next(doc for doc in text.split("\n---\n") if "\nname: renamed\n" in doc and "kind: event\n" in doc)
    edits = [{"file": "model/directory.esdm.yaml", "from": renamed,
              "to": renamed.split("\ndata:\n")[0] + "\ndata: " + json.dumps(suite["data"]["schema"])},
             {"file": "model/directory.esdm.yaml", "to": "", "from": "  - boundedContext: listing\n    aggregate: company\n"
              "    event: renamed\n    rule: Set name to the event's name.\n"}]
    body = """import copy, datetime
from shared import events, inputs
from shared.errors import DomainViolation
TYPE = "directory.company.renamed"
def refusal(check):
    try:
        check()
        return {"value": "accepted"}
    except (DomainViolation, events.UndecodableEvent) as error:
        path, _ = next(inputs.issues(events.SHAPES[TYPE], payload))
        assert inputs.at(path) in str(error)
        return {"error": "SCHEMA_MISMATCH", "path": list(path)}
answers = []
for i in input:
    payload = i["payload"]
    before = copy.deepcopy(payload)
    stored = events.StoreEvent("1", 1, TYPE, "/company/c1", payload, datetime.datetime.now(datetime.timezone.utc))
    told = [refusal(lambda: events.written([events.DomainEvent(TYPE, payload)])), refusal(lambda: events.decoded(stored))]
    assert payload == before
    answers.append(told)
return answers"""
    for target in BOTH:
        answers = ask_app(family_app(example, target, edits), body, inputs_of(suite))
        check_all(suite, [a[0] for a in answers])
        check_all(suite, [a[1] for a in answers])


# blueprint-test: V.parse-params
def test_parse_params():
    suite = load("parse-params")
    body = """from django.http import QueryDict
from shared.query import QueryRefusal, parse_params
def ask(i):
    spec = {"name": i["query"], "params": i["parameters"]["properties"], "required": i["parameters"].get("required", [])}
    try:
        return {"value": parse_params(spec, dict(QueryDict(i["raw"]).lists()))}
    except QueryRefusal as refusal:
        told = refusal.body()
        return {"error": told["error"], **told["details"]}
return [ask(i) for i in input]"""
    check_all(suite, ask_app(family_app("0008-query-parameters", BOTH[0]), body, inputs_of(suite)))


# blueprint-test: V.state-machine
def test_state_machine():
    suite, data = load("state-machine"), None
    data = suite["data"]
    body = """import importlib
from shared.errors import DomainViolation
from shared.events import DomainEvent
def ask(i):
    module = importlib.import_module(i["module"])
    history = [DomainEvent(e["type"], e["data"]) for e in i["history"]]
    try:
        decided = getattr(module, "decide_" + i["command"].replace("-", "_"))(module.fold("i1", history), i["data"])
        after = module.fold("i1", [*history, *decided])
        return {"value": {"event": decided[0].type, "state": getattr(after, "status", None)}}
    except DomainViolation as error:
        return {"error": error.details()["errorCode"], "message": str(error)}
return [ask(i) for i in input]"""
    answers = {}
    for name, model in data["models"].items():
        cases = [case for case in suite["cases"] if case["input"]["model"] == name]
        of = name if name in data["events"] else "library"
        files = family_app(model["example"], BOTH[0], model["edits"], model["folder"])
        asked = []
        for case in cases:
            at = next(f for f in files if f.endswith(f"/aggregates/{case['input']['aggregate'].replace('-', '_')}.py"))
            sent = data["commands"][of][case["input"]["command"]]
            asked.append({**case["input"], "module": at[:-3].replace("/", "."), "data": sent.get("data", sent),
                          "history": [data["events"][of][e] for e in case["input"]["history"]]})
        answers |= {case["id"]: answer for case, answer in zip(cases, ask_app(files, body, asked))}
    check_all(suite, [answers[case["id"]] for case in suite["cases"]])


def ask_boundaries(suite: dict, cases: list[dict], body: str) -> list:
    answers = {}
    for name, model in suite["data"]["models"].items():
        asked = [case for case in cases if case["input"]["model"] == name]
        if asked:
            got = ask_app(family_app(model["example"], BOTH[0], model["edits"]), BOUNDARY + body,
                          {"events": suite["data"].get("events"), "cases": [case["input"] for case in asked]})
            answers |= {case["id"]: answer for case, answer in zip(asked, got)}
    return [answers[case["id"]] for case in cases]


BOUNDARY = """import json
from shared import boundaries
def judge(stored, event, bound=None, allowed=()):
    stored, event = [(e["type"], e["data"]) for e in stored], (event["type"], event["data"])
    told = []
    for found in boundaries.plan([event], None if bound is None else boundaries.bound(bound["boundary"], bound["keys"])):
        own = [item for item in stored if boundaries.belongs(found, item)]
        told.append({"boundary": found.boundary.name, "keys": found.keys, "breaks": boundaries.check(found, own, [event], tuple(allowed))})
    return sorted(told, key=lambda t: (t["boundary"], json.dumps(t["keys"], sort_keys=True)))
"""


# blueprint-test: V.boundary-check
def test_boundary_check():
    suite = load("boundary-check")
    check_all(suite, ask_boundaries(suite, suite["cases"], """
return [{"value": judge(i["stored"], i["append"], i.get("bound"), i.get("allowed", ()))} for i in input["cases"]]"""))


def boundary_log(suite: dict, cases: list[dict]) -> None:
    check_all(suite, ask_boundaries(suite, cases, """
def ask(i):
    log, told = [], []
    for name in i["appends"]:
        event = input["events"][name]
        refused = [j["keys"]["email"] for j in judge(log, event) if j["breaks"] is not None]
        if not refused:
            log.append(event)
        told.append(refused)
    return {"value": told}
return [ask(i) for i in input["cases"]]"""), cases)


# blueprint-test: V.boundary-log-sample
def test_boundary_log_sample():
    suite = load("boundary-log")
    boundary_log(suite, [case for case in suite["cases"] if case["id"] in suite["data"]["sample"]])


# blueprint-test: V.boundary-log
@full
def test_boundary_log():
    suite = load("boundary-log")
    boundary_log(suite, suite["cases"])


# --- queries, on a real MongoDB through the HTTP routes ---

QUERIES = """import json
from django.test import Client
from shared import readiness
from shared.query import words
models = {model.name: model for _, model in readiness.READ_MODELS}
filled = []
client = Client(raise_request_exception=False)
def fill(name, model, rows):
    if filled == [name]:
        return
    filled[:] = [name]
    model.rows.delete_many({})
    for n, row in enumerate(rows):
        model.insert(row["id"], {key: value for key, value in row.items() if key != "id"}, n + 1)
    readiness.ensure_indexes()
    readiness.upgrade_rows()
def ask(query, request):
    response = client.get("/" + input["context"] + "/" + query + ("?" + request if request else ""))
    body = json.loads(response.content)
    if response.status_code != 200:
        details = body.get("details", {})
        return {"error": body["error"], **{key: details.get(key) for key in ("errorCode", "query", "parameter")}}
    items = body.pop("items")
    return {"value": {"ids": [item["id"] for item in items], **body}}
model = models[input["collection"]]
answers = []
for i in input["requests"]:
    fill(i["name"], model, i["rows"] if isinstance(i["rows"], list) else input["rows"][i["rows"]])
    answers.append(ask(i["query"], i["request"]))
return answers"""


def ask_queries(files: dict[str, str], query: str, rows: dict, requests: list[dict]) -> list:
    """Every request through the route of its query; the rows are written as the projection writes them."""
    at = next(path for path in files if path.endswith("/finders.py") and f"\ndef {query.replace('-', '_')}(" in files[path])
    context = at.split("/")[0]
    constant = re.search(rf"def {query.replace('-', '_')}\(.*?run_store\(\w+, (\w+)\.reader", files[at], re.DOTALL)[1]
    collection = re.search(rf"\n{constant} = ReadModel\(\s*\"(\w+)\"", files[f"{context}/projections.py"])[1]
    env = {**stores.mongo(), **stores.esdb()}
    try:
        asked = [{"name": r["rows"], "query": query, **r} for r in requests]
        return ask_app(files, QUERIES, {"context": context, "collection": collection, "rows": rows, "requests": asked}, env)
    finally:
        stores.drop(env)


def list_answers(suite: dict, example: str) -> None:
    files = family_app(example, ESDB)
    answers = {}
    for query in sorted({case["input"]["query"] for case in suite["cases"]}):
        cases = [case for case in suite["cases"] if case["input"]["query"] == query]
        asked = [{"rows": c["input"]["rows"], "request": c["input"]["request"]} for c in cases]
        answers |= {c["id"]: a for c, a in zip(cases, ask_queries(files, query, suite["data"], asked))}
    check_all(suite, [answers[case["id"]] for case in suite["cases"]])


# blueprint-test: V.list
def test_list():
    list_answers(load("list"), "0008-query-parameters")


# blueprint-test: V.search-cases
def test_search_cases():
    list_answers(load("search-cases"), "0009-search-index")


def joined(*parts: str) -> str:
    return "&".join(part for part in parts if part)


def number(page: str, name: str, fallback: int) -> int:
    return int(parse_qs(page).get(name, [fallback])[0])


def judge(name: str, wanted: list[tuple[str, dict]], answers: list) -> None:
    failures = [f"{name}/{case}: got {got}, want {want}" for (case, want), got in zip(wanted, answers) if not same(got, {"value": want})]
    report(name, failures, len(wanted))


def list_product(places: list[dict], suite: dict) -> None:
    (model,) = suite["data"]["models"].values()
    cases = {case["id"]: case for case in suite["cases"]}
    wanted, requests = [], []
    for place in places:
        case = cases[place["case"]]
        order, page = suite["data"]["orders"][place["order"]], suite["data"]["pages"][place["page"]]
        n, size = number(page, "page", 1), number(page, "pageSize", 10)
        want = case["expect"]["value"]
        wanted.append((f"{case['id']} {joined(order, page)}",
                       {"total": want["total"], "ids": want["ids"][place["order"]][(n - 1) * size:n * size]}))
        requests.append({"rows": "all", "request": joined(case["input"]["filter"], order, page)})
    files = family_app(model["example"], ESDB, model["edits"])
    query = suite["cases"][0]["input"]["query"]
    judge("list-product", wanted, ask_queries(files, query, {"all": suite["data"]["rows"]}, requests))


# blueprint-test: V.list-product-sample
def test_list_product_sample():
    suite = load("list-product")
    list_product(suite["data"]["sample"], suite)


# blueprint-test: V.list-product
@full
def test_list_product():
    suite = load("list-product")
    orders, pages = range(len(suite["data"]["orders"])), range(len(suite["data"]["pages"]))
    list_product([{"case": c["id"], "order": o, "page": p} for c in suite["cases"] for o in orders for p in pages], suite)


def search_product(places: list[dict], suite: dict) -> None:
    from esdm2python.runtime.query import words

    data = suite["data"]
    cases = {case["id"]: case for case in suite["cases"]}
    files = family_app("0009-search-index", ESDB)
    rows = {"all": data["rows"], "tuned": [{f: row[f] for f in data["tunedFields"] if f in row} for row in data["rows"]]}
    for query in sorted({case["input"]["query"] for case in suite["cases"]}):
        wanted, requests = [], []
        for place in places:
            case = cases[place["case"]]
            if case["input"]["query"] != query:
                continue
            order, page = data["orders"][query][place["order"]], data["pages"][query][place["page"]]
            n, size = number(page, "page", 1), number(page, "pageSize", 15)
            want = case["expect"]["value"]
            ids = want["ids"][place["order"]][(n - 1) * size:n * size]
            near = parse_qs(order).get("near", [None])[0]
            answer = {"ids": ids, "total": want["total"], **({"facets": want["facets"]} if "facets" in want else {})}
            if near is not None or words(parse_qs(case["input"]["words"]).get("q", [""])[0]):
                answer["hits"] = [{"matchedIn": want.get("matchedIn", {}).get(i, []),
                                   **({} if near is None else {"distance": data["distances"][near][i]})} for i in ids]
            wanted.append((f"{case['id']} {joined(order, page)}", answer))
            requests.append({"rows": "tuned" if query.endswith("-tuned") else "all",
                             "request": joined(case["input"]["words"], case["input"]["filter"], order, page)})
        if requests:
            judge("search", wanted, ask_queries(files, query, rows, requests))


# blueprint-test: V.search-sample
def test_search_sample():
    suite = load("search")
    search_product(suite["data"]["sample"], suite)


# blueprint-test: V.search
@full
def test_search():
    suite = load("search")
    data = suite["data"]
    search_product([{"case": c["id"], "order": o, "page": p} for c in suite["cases"]
                    for o in range(len(data["orders"][c["input"]["query"]]))
                    for p in range(len(data["pages"][c["input"]["query"]]))], suite)


# --- generate ---


# blueprint-test: V.model-gates
def test_model_gates(tmp_path):
    suite = load("model-gates")

    def ask(case: dict) -> dict:
        given, expect = case["input"], case["expect"]
        folder = example_dir(tmp_path / case["id"], given["example"], given["edits"])
        if "options" in given:
            (folder / "esdmgen.yaml").write_text(json.dumps({"options": given["options"]}))
        out = subprocess.run([sys.executable, "-m", "esdm2python.cli", "generate", str(folder), "--target", ADAPTERS[POSTGRES]().name(),
                              "--skip-lint", *(["--strict"] if given.get("strict") else [])],
                             capture_output=True, text=True, check=False, env=app_env())
        written = any(folder.glob("generated/**/manage.py"))
        lines = [line.strip() for line in (out.stdout + out.stderr).splitlines() if re.match(r"\s*(error|warning) ", line)]
        shutil.rmtree(folder)
        refused = "error" in expect
        head = f"error {expect['error']}: " if refused else f"warning {expect.get('warning')}: "
        told = any(line.startswith(head) and all(name in line for name in expect.get("names", [])) for line in lines)
        right = out.returncode == (1 if refused else 0) and written == (not refused)
        return expect if right and (told or not refused and "warning" not in expect) else {"code": out.returncode, "written": written, "lines": lines}

    with ThreadPoolExecutor(6) as pool:
        check_all(suite, list(pool.map(ask, suite["cases"])))


# --- the event store ---


# blueprint-test: V.store-time
def test_store_time():
    suite = load("store-time")
    body = """
from shared.store import _event
return [{"value": _event({"id": "1", "time": i["time"], "subject": "/a/1", "type": "t", "data": {}}).time} for i in input]
"""
    check_all(suite, ask_app(family_app("library", ESDB), body, inputs_of(suite)))
    # PostgreSQL keeps microseconds: what has more digits can never stand in the store
    held = [case for case in suite["cases"] if not re.search(r"\.\d{7,}", case["input"]["time"])]
    body = """
import psycopg
from shared import inputs, store
store.prepare()
with psycopg.connect(store.conninfo(), autocommit=True) as db:
    for n, i in enumerate(input):
        db.execute("INSERT INTO eventstore (subject, playhead, type, source, payload, recorded_on) "
                   "VALUES (%s, 1, 't', 's', '{}', %s::text::timestamptz)", (f"/a/{n}", i["time"]))
return [{"value": event.time} for event in reversed(store.recent(len(input)))]
"""
    env = stores.postgres()
    try:
        check_all(suite, ask_app(family_app("library", POSTGRES), body, [case["input"] for case in held], env), held)
    finally:
        stores.drop(env)


# blueprint-test: V.hash-chain
def test_hash_chain(tmp_path):
    suite = load("hash-chain")
    body = """
import psycopg
from psycopg.types.json import Jsonb
from shared import inputs, store
store.prepare()
answers = []
with psycopg.connect(store.conninfo(), autocommit=True) as db:
    for i in input:
        row = db.execute(
            "INSERT INTO eventstore (id, subject, playhead, type, source, correlation_id, causation_id, payload, recorded_on) "
            "OVERRIDING SYSTEM VALUE VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::text::timestamptz) RETURNING predecessor_hash, hash",
            (i["id"], i["subject"], i["id"], i["type"], i["source"], i["correlation"], i["causation"], Jsonb(inputs.plain(i["data"])), i["time"])
        ).fetchone()
        answers.append({"value": {"predecessorHash": row[0], "hash": row[1]}})
return answers
"""
    app = write_files(tmp_path, family_app("library", POSTGRES))
    env = stores.postgres()
    try:
        check_all(suite, ask_in(app, body, inputs_of(suite), env))
        told = ops_in(app, ["verify"], env)
        assert (told["code"], told["answer"]) == (0, {"intact": True, "brokenAt": None, "checked": 12, "unchecked": 0}), told
    finally:
        stores.drop(env)


# --- process managers ---

PM_EXAMPLES = {"loan-watch": "library", "trial-expiry": "0006-process-manager"}


def ask_managers(cases: list[dict], prepared: list, body: str) -> list:
    """Asks the cases of each manager in the app of its example, and puts the answers back in order."""
    answers: list = [None] * len(cases)
    for manager, example in PM_EXAMPLES.items():
        places = [i for i, case in enumerate(cases) if case["input"].get("manager", "loan-watch") == manager]
        if places:
            head = PURE_RUN + f"\ndefinition = next(d for d in DEFINITIONS if d.name == {manager!r})\n"
            got = ask_app(family_app(example, POSTGRES), head + body, [prepared[i] for i in places])
            for place, answer in zip(places, got):
                answers[place] = answer
    return answers


# blueprint-test: V.pm-step
def test_pm_step():
    suite = load("pm-step")
    body = """
answers = []
for i in input:
    record, trigger = stored(definition, i["record"]), i["trigger"]
    step = on_event(definition, record, trigger["event"]) if "event" in trigger else (
        on_timer(definition, record, trigger["timer"], trigger["armingId"]))
    answers.append({"value": None if step is None else step.record})
return answers
"""
    check_all(suite, ask_managers(suite["cases"], inputs_of(suite), body))


def pm_sequence(suite: dict, cases: list[dict]) -> None:
    def prepared(case: dict) -> list[dict]:
        events = suite["data"]["events"][case["input"]["manager"]]
        return [{**t, "event": feed_event(events, t["event"], t["instance"], t["at"])} if "event" in t else t
                for t in case["input"]["triggers"]]

    body = """
def run(triggers):
    records, applied = {}, []
    for t in triggers:
        record = records.get(t["instance"])
        step = on_event(definition, record, t["event"]) if "event" in t else (
            on_timer(definition, record, t["timer"], t["armingId"]))
        applied.append(step is not None)
        if step is not None:
            before = [] if record is None else record["outbox"]
            records[t["instance"]] = {**step.record, "outbox": [*before, *step.commands]}
    return {"applied": applied, "records": [records[i] for i in ("i1", "i2") if i in records]}
return [{"value": run(triggers)} for triggers in input]
"""
    check_all(suite, ask_managers(cases, [prepared(case) for case in cases], body), cases)


# blueprint-test: V.pm-sequence-sample
def test_pm_sequence_sample():
    suite = load("pm-sequence")
    pm_sequence(suite, [case for case in suite["cases"] if case["id"] in suite["data"]["sample"]])


# blueprint-test: V.pm-sequence
@full
def test_pm_sequence():
    suite = load("pm-sequence")
    pm_sequence(suite, suite["cases"])


# blueprint-test: V.pm-schedule
def test_pm_schedule():
    suite = load("pm-schedule")
    prepared = [[(step, feed_event(suite["data"]["events"], step["event"], step["instance"], step["at"]))
                 for step in schedule(case["input"]["seed"])] for case in suite["cases"]]
    body = """
import datetime
now = iso(datetime.datetime.now(datetime.timezone.utc))
return [{"value": pure_run(definition, steps, now)} for steps in input]
"""
    check_all(suite, ask_managers(suite["cases"], prepared, body))


# blueprint-test: V.pm-commit-guard
def test_pm_commit_guard():
    suite = load("pm-commit-guard")
    body = """
from shared import workers
from shared.process_manager import CommitGuard, Step, fresh
manager = next(m for m in workers.PROCESS_MANAGERS if m.definition.name == "loan-watch")
answers = []
for i in input:
    manager.instances.delete_many({})
    if i["stored"] is not None:
        manager.instances.insert_one(dict(i["stored"]))
    key, guard = (i["stored"] or {}).get("_id", "l1"), i["guard"]
    record = {**fresh(manager.definition, key), "state": {"id": key, "marker": "this step"}, "position": guard["position"]}
    told = manager.commit(Step(record, [], []), CommitGuard(guard["kind"], guard["position"], guard.get("timer"), guard.get("armingId")))
    written = ((manager.instances.find_one({"_id": key}) or {}).get("state") or {}).get("marker") == "this step"
    answers.append({"value": told} if told == written else {"told": told, "written": written})
return answers
"""
    env = stores.mongo()
    try:
        check_all(suite, ask_app(family_app("library", POSTGRES), body, inputs_of(suite), env))
    finally:
        stores.drop(env)


# --- the failure rule ---

TLS_FAILURES = ("tls-closed-by-peer", "tls-handshake", "tls-certificate", "tls-version")

# Every transport failure comes from a real socket that breaks in the way the case names.
CLASSIFY = '''
import json, os, socket, ssl, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pymongo.errors import OperationFailure, WaitQueueTimeoutError
from shared import errors, inputs, store
from shared import subscriptions as rule
from shared.events import DomainEvent

rule.STORES[:] = [store]
pg = input["postgres"]
store.STALL_MS = store.READ_DEADLINE_MS = 400

def alert(code):
    return bytes([21, 3, 3, 0, 2, 2, code])

def serve(failure, conn):
    # a peer that closes while bytes wait unread sends a reset; one that has read them ends the connection
    if failure == "connection-reset":
        time.sleep(0.05)
        return conn.close()
    conn.recv(65536)
    if failure == "broken-pipe":
        return conn.close()
    if failure == "timeout":
        return HELD.append(conn)
    if failure == "tls-handshake":
        conn.sendall(alert(40))
    if failure == "tls-version":
        conn.sendall(alert(70))
    if failure == "malformed-http":
        conn.sendall(b"NOT HTTP AT ALL\\r\\n\\r\\n")
    if failure == "body-ends-early":
        conn.sendall(b'HTTP/1.1 200 OK\\r\\ncontent-length: 500\\r\\n\\r\\n{"type":"ev')
    time.sleep(0.02)
    conn.close()

HELD = []

def peer(failure):
    listener = socket.create_server(("127.0.0.1", 0))
    def run():
        while True:
            conn, _ = listener.accept()
            if failure == "tls-certificate":
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(input["cert"], input["key"])
                try:
                    HELD.append(context.wrap_socket(conn, server_side=True))
                except OSError:
                    pass
                continue
            threading.Thread(target=quietly, args=(failure, conn), daemon=True).start()
    threading.Thread(target=run, daemon=True).start()
    return listener.getsockname()[1]

def quietly(failure, conn):
    try:
        serve(failure, conn)
    except OSError:
        pass

def free_port():
    with socket.create_server(("127.0.0.1", 0)) as listener:
        return listener.getsockname()[1]

def failing(call):
    try:
        call()
    except Exception as error:
        return error
    raise SystemExit("the call did not fail")

def to(port, scheme="http"):
    os.environ.update(DB_HOST="127.0.0.1", DB_PORT=str(port), ESDB_URL=f"{scheme}://127.0.0.1:{port}", ESDB_API_TOKEN="t", DB_PASSWORD="t")
    if not pg:
        store._LOCAL.state = None

def transport(failure):
    to(free_port() if failure == "connection-refused" else peer(failure), "https" if failure in input["tls"] else "http")
    if failure == "broken-pipe":
        wide = DomainEvent("test.a.b", {"x": "x" * 20_000_000})
        return failing(lambda: store.append("/a/1", [wide], []))
    return failing(lambda: store.load("/a/1"))

def answered(i):
    body = i.get("body", "")
    if "code" in i:
        error = {"code": "https://docs.eventsourcingdb.io/errors/" + i["code"], "description": "m"}
        body = "".join(json.dumps(item) + chr(10) for item in ({"type": "error", "data": error}, {"type": "end", "data": {}}))
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.send_response(i["status"])
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())
        def log_message(self, *_):
            pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    to(server.server_port)
    return failing(lambda: store.append("/a/1", [DomainEvent("test.a.b", {})], []))

REFUSALS = {
    "ILLEGAL_TRANSITION": lambda: errors.IllegalTransition("c", "s"),
    "GUARD_VIOLATION": lambda: errors.GuardViolation("c", "g"),
    "INVARIANT_VIOLATION": lambda: errors.InvariantViolation("c", "i", "b"),
    "SUBJECT_NOT_PRISTINE": lambda: errors.SubjectNotPristine("/a/1"),
    "INVALID_ID": lambda: errors.invalid_id(),
    "INVALID_INPUT": lambda: inputs.BadInput("m"),
    "SCHEMA_MISMATCH": lambda: errors.EventSchemaMismatch("t", "a"),
    "CONCURRENCY_CONFLICT": lambda: errors.concurrency_conflict("c", 3),
    "CONCURRENT_WRITE": lambda: errors.concurrent_write("c", "b", 16),
}

def around(error, links):
    for _ in range(links):
        outer = RuntimeError("around it")
        outer.__cause__ = error
        error = outer
    return error

def exhausted(which):
    if which == "mongodb":
        return WaitQueueTimeoutError("no connection in time")
    pool = store._Pool(1)
    pool.slots.acquire(0)
    def wait():
        with pool.within(20, "a read"):
            pass
    return failing(wait)

def build(i):
    kind = i["source"]
    if kind == "postgresql":
        import psycopg
        return psycopg.errors.lookup(i["sqlstate"])("m") if i["sqlstate"] != "08P01" else psycopg.errors.ProtocolViolation("m")
    if kind == "pool":
        return exhausted(i["store"])
    if kind == "mongodb":
        return OperationFailure("m", i["code"], {"errorLabels": i["labels"]})
    if kind == "eventsourcingdb":
        return answered(i)
    if kind == "transport":
        return transport(i["failure"])
    if kind == "app":
        return REFUSALS[i["errorCode"]]()
    if kind == "wrapped":
        return around(build(i["root"]), i["links"])
    return RuntimeError(i["message"])

KINDS = {rule.TRANSIENT: "transient", rule.REFUSAL: "final"}
answers = []
for i in input["cases"]:
    error = build(i)
    kind = rule.classify(error)
    value = KINDS.get(kind) or ("misconfigured" if rule.configuration(error) else "counted")
    answers.append({"value": value, "told": repr(error)[:300]})
return answers
'''


# blueprint-test: V.classify
def test_classify(tmp_path):
    suite = load("classify")
    made = subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                           "-days", "1", "-subj", "/CN=127.0.0.1", "-keyout", tmp_path / "key.pem", "-out",
                           tmp_path / "cert.pem"], capture_output=True, text=True)
    assert made.returncode == 0, made.stderr

    # the store of one target never throws what only the driver of the other one knows
    def foreign(target: str, given: dict) -> bool:
        if target == ESDB:
            return given.get("root", given)["source"] == "postgresql" or given.get("store") == "postgresql"
        return given["source"] == "eventsourcingdb" or given.get("failure") in (*TLS_FAILURES, "malformed-http", "body-ends-early")

    asked = set()
    for target in BOTH:
        cases = [case for case in suite["cases"] if not foreign(target, case["input"])]
        answers = ask_app(family_app("library", target), CLASSIFY, {
            "postgres": target == POSTGRES, "tls": TLS_FAILURES, "cert": str(tmp_path / "cert.pem"),
            "key": str(tmp_path / "key.pem"), "cases": [case["input"] for case in cases]})
        told = [f"{target} {case['id']}: {answer}" for case, answer in zip(cases, answers, strict=True)
                if answer["value"] != case["expect"]["value"]]
        assert told == []
        check_all(suite, [{"value": answer["value"]} for answer in answers], cases)
        asked |= {case["id"] for case in cases}
    assert len(asked) == len(suite["cases"])


# --- the conformance runner ---


# blueprint-test: V.runner-capture
def test_runner_capture():
    check(load("runner-capture"), lambda case: {"value": c4.capture(**case["input"])})


# blueprint-test: V.runner-normalize
def test_runner_normalize():
    def run(case: dict) -> dict:
        given = case["input"]
        return {"value": c4.normalize(given["endpoint"], given["sorted"], given["captures"], given["body"])}

    check(load("runner-normalize"), run)


# blueprint-test: V.runner-compare
def test_runner_compare():
    suite = load("runner-compare")
    registry = suite["data"]["registry"]
    check(suite, lambda case: {"value": c4.compare(**case["input"], registry=registry)})
