"""What load conformance (esdm-bench `conform`, level 2) found on both targets: lost updates,
500s for a lost race and odd input, a write the store refused read as a lost race (or the
reverse), an app stopped by one odd create, full scans and missing read-model indexes. Each
test names the wrong implementation it catches."""

from __future__ import annotations

import json
import types

import pytest

from esdm2python import queries as q0008
from esdm2python.inputs import INPUTS
from support import ADAPTERS, files, model_of, needs_esdb, needs_pg, run_driver, store_env, write
from support_b import memory_app

DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter = ADAPTERS
_model = model_of


def _files(adapter, name: str) -> dict[str, str]:
    return files(adapter, name)


# --- a mutate decides on the version it read, also on a boundary path -------------------------


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_boundary_commands_also_append_on_the_version_they_read(emitted, adapter):
    # catches the 0007 path guarding only on "the subject has events", so renew-loan raced
    store, imp = memory_app(emitted, adapter)
    app = imp("cataloging.application").LibraryApp()
    write_module = imp("shared.write")
    judged: list = []
    write_module.store.guard = lambda boundary, keys, judge, selector=None: judged.append(boundary["name"]) or ("guard", "", None)
    loan = app.run_open_loan("c1", "r1", "a@b.de", "Momo", "2026-02-01", "2026-01-25")
    app.run_renew_loan(loan, "2026-03-01", "2026-02-25")
    kinds = [kind for kind, _, _ in store.appends[-1]]
    assert kinds[0] == "on-version" and "at-most-two-renewals" in judged


DRIVER = r'''
import json, uuid
from shared import store, subscriptions as rule
from shared.events import DomainEvent

rule.STORES[:] = [store]
store.prepare()
subject = f"/copy/{uuid.uuid4().hex}"
event = [DomainEvent("library.copy.copy-shelved", {"id": "x", "status": "available"})]
out = {}
store.append(subject, event, [store.is_subject_pristine(subject)])
version = store.load(subject).version
for name, pre in (("taken", [store.is_subject_pristine(subject)]), ("stale", [store.is_subject_on_version(subject, "999999")]),
                  ("second", [store.is_subject_pristine(f"/copy/{uuid.uuid4().hex}"), store.is_subject_on_version(subject, "999999")])):
    try:
        store.append(subject, event, pre)
        out[name] = "appended"
    except store.PreconditionFailed as lost:
        out[name] = [lost.which, rule.classify(lost)]
store.append(subject, event, [store.is_subject_on_version(subject, version)])
out["versions"] = [version, store.load(subject).version]
print(json.dumps(out))
'''


@pytest.mark.parametrize("adapter", [pytest.param(DjangoEventSourcingAdapter, marks=needs_pg, id="pg"),
                                     pytest.param(DjangoEventSourcingDbAdapter, marks=needs_esdb, id="esdb")])
def test_a_broken_precondition_is_a_lost_race_that_names_its_precondition(tmp_path, adapter):
    # catches a 409 read by a substring (any refusal retried as a lost race), and a lost race
    # read as a refusal, against the real store
    app = write(tmp_path, _files(adapter, "library"))
    done = run_driver(app, DRIVER, store_env(adapter))
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out["taken"] == [0, "transient"] and out["stale"] == [0, "transient"]
    assert out["second"] == [1, "transient"]
    assert out["versions"][0] != out["versions"][1]


# --- odd input: 400, never a 500 or a stored null ------------------------------------------


@pytest.fixture()
def inputs():
    module = types.ModuleType("inputs")
    exec(compile(INPUTS, "shared/inputs.py", "exec"), module.__dict__)
    return module


# the wrong values `conform` sends per declared type, plus null
WRONG = {
    "string": [12345, {"$gt": ""}, ["x"], None],
    "integer": ["zwölf", 1.5, 1e300, True, None, 2**64],
    "number": ["abc", True, None, float("inf")],
    "boolean": ["ja", 1, None],
    "array": ["x", {"a": 1}, None],
}
READERS = {"string": "text", "integer": "integer", "number": "number", "boolean": "boolean", "array": "array"}


def test_inputs_refuse_wrong_types_and_nulls(inputs):
    # catches float("abc") / int("zwölf") as a 500, and str(None) or a null stored as a value
    for kind, values in WRONG.items():
        read = getattr(inputs, READERS[kind])
        for value in values:
            with pytest.raises(inputs.BadInput) as refused:
                read({"f": value}, "f")
            assert refused.value.body("cmd")["details"] == {"errorCode": "INVALID_INPUT", "command": "cmd", "field": "f"}
    with pytest.raises(inputs.BadInput):
        inputs.array({"f": ["a", 1]}, "f", [], "string")
    with pytest.raises(inputs.BadInput):
        inputs.text({"f": "a\x00b"}, "f")


def test_inputs_keep_valid_values_and_defaults(inputs):
    # catches a reader so strict that a sent integer for a number or a missing field fails
    assert inputs.number({"lat": 51}, "lat") == 51.0
    assert inputs.integer({"year": 2005.0}, "year") == 2005
    assert inputs.text({}, "title", "") == ""
    assert inputs.array({}, "subjects", []) == []
    assert inputs.boolean({"done": False}, "done") is False


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_views_read_every_field_through_the_typed_inputs(adapter):
    # catches a view going back to float(data.get(...)) / str(data.get(...)) coercion
    for app in ("library", "search", "directory", "todo"):
        emitted_files = _files(adapter, app)
        assert "shared/inputs.py" in emitted_files
        for path, text in emitted_files.items():
            if not path.endswith("/views.py") or path.startswith(("dev/", "shared/")):
                continue
            calls = [line for line in text.splitlines() if "lambda: app." in line]
            assert all("float(data.get(" not in c and "int(data.get(" not in c and "str(data.get(" not in c for c in calls), path
            if calls:
                assert "answer = to_http(error, command)" in text


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_odd_create_answers_400_and_never_reaches_the_store(emitted, adapter):
    # catches the poisoned app: a null list stored, and the projection failed on it for every request after
    from django.conf import settings

    if not settings.configured:
        settings.configure(DEFAULT_CHARSET="utf-8")
    store, imp = memory_app(emitted, adapter)
    app = imp("cataloging.application").LibraryApp()
    views, inputs = imp("circulation.views"), imp("shared.inputs")
    answer = views._run(app, lambda: app.run_add_copy(
        inputs.text({}, "titleId", ""), "t", "a", inputs.array({"subjects": None}, "subjects", [], "string"),
        "g", "b", 1.0, 1.0, "i", "s"), "add-copy")
    assert answer.status_code == 400
    assert json.loads(answer.content)["details"]["field"] == "subjects"
    assert store.events == []


# --- narrowing inside the store and the indexes that serve it -------------------------------


def _runtime(files):
    runtime = types.ModuleType("query_runtime")
    exec(compile(files["shared/query.py"], "shared/query.py", "exec"), runtime.__dict__)
    return runtime


def _specs(files, finders):
    source = "\n".join(line for line in files[finders].splitlines() if not line.startswith(("from ", "import ")))
    scope: dict = {}
    exec(compile(source, finders, "exec"), scope)
    return {k: v for k, v in scope.items() if k.startswith("SPEC_")}


class FilterStore:
    """The store contract with every filter op, counting the rows it hands out."""

    OPS = {
        "eq": lambda v, x: v == x,
        "in": lambda v, x: v in x,
        "has": lambda v, x: isinstance(v, list) and x in v,
        "any": lambda v, x: isinstance(v, list) and any(i in x for i in v),
    }

    def __init__(self, rows) -> None:
        self.docs, self.fetched = rows, 0

    def vocabulary(self):
        return set(), set()

    def find(self, words, filters):
        out = [r for r in self.docs if all(self.OPS[op](r.get(f), v) for op, f, v in filters)]
        self.fetched += len(out)
        return out


def _companies() -> list[dict]:
    return [{"id": f"c{n}", "slug": f"s{n}", "name": f"Firma {n}", "district": "XX" if n < 3 else "ML",
             "branchCodes": ["99.99"] if n in (7, 8) else ["25.62", "28.41"], "listedOn": "2026-01-01"} for n in range(3000)]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_directory_branch_constraints_narrow_in_the_store(adapter):
    # catches `list contains(row.branchCodes, branch)` and `some code in ...` left to a full scan
    files = _files(adapter, "directory")
    runtime, specs = _runtime(files), _specs(files, "listing/finders.py")
    spec = specs["SPEC_FIND_COMPANIES"]
    rows = _companies()
    for query, fetched in (({"branch": ["99.99"]}, 2), ({"branches": ["99.99", "11.11"]}, 2), ({"districts": ["XX"]}, 3)):
        store = FilterStore(rows)
        assert runtime.run_store(spec, store, query) == runtime.run(spec, rows, query), query
        assert store.fetched == fetched, query


def test_mongo_rows_turn_has_and_any_into_element_matches(emitted):
    # catches `has` / `any` sent to Mongo as a whole-array equality (no row would match)
    mongo = emitted(_files(DjangoEventSourcingDbAdapter, "library"))("shared.mongo")
    seen: list = []
    collection = types.SimpleNamespace(find=lambda query, projection: seen.append(query) or [])
    mongo.Rows(collection, {}).find(None, [("has", "branchCodes", "99.99"), ("any", "branchCodes", ["1"])])
    assert seen == [{"$and": [{"branchCodes": {"$eq": "99.99"}}, {"branchCodes": {"$in": ["1"]}}]}]


EXPECTED_INDEXES = {
    ("directory", "companies"): ["district", "branchCodes", "slug"],
    ("library", "catalog"): ["status"],
    ("library", "fines"): ["readerId", "status"],
    ("library", "loans"): ["readerId", "copyId", "status"],
    ("library", "readers"): ["status", "cardNumber"],
    ("library", "titles"): ["genre", "authors", "isbn"],
}


def test_index_fields_follow_the_query_constraints():
    # catches a read model whose constraint fields have no index (every filter a full scan)
    for (app, rm_name), fields in EXPECTED_INDEXES.items():
        model = _model(app)
        context = next(c for c in model.bounded_contexts if c.read_model(rm_name))
        assert q0008.index_fields(context.queries, context.read_model(rm_name)) == fields, (app, rm_name)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_both_targets_create_the_read_model_indexes_at_boot(emitted, adapter):
    # catches indexes derived but never created: every constraint filter a full scan
    for app, module, collections in (("directory", "listing.projections", {"rm_companies": ["district", "branchCodes", "slug"]}),
                                     ("library", "circulation.projections", {"rm_loans": ["readerId", "copyId", "status"],
                                                                             "rm_catalog": ["status"]})):
        projections = emitted(_files(adapter, app))(module)
        created: dict[str, list] = {}

        class Collection:
            def __init__(self, name) -> None:
                self.name = self.full_name = name
                self.database = Db()  # the search index's vocabulary sits beside it

            def create_index(self, keys, **options) -> None:
                created.setdefault(self.name, []).append(keys if isinstance(keys, str) else keys[0][0])

            def __getattr__(self, name):
                return lambda *args, **kwargs: []

        Db = type("Db", (), {"__getitem__": lambda self, name: Collection(name)})
        projections.get_db = lambda: Db()
        projections.prepare()
        for collection, fields in collections.items():
            assert set(fields) <= set(created[collection]), (app, collection, created.get(collection))


def test_gunicorn_keeps_idle_connections_longer_than_a_client_pool():
    # catches keepalive 5: gunicorn closed pooled connections while the client sent a create on them
    from esdm2python import servers

    scope: dict = {}
    exec(compile(servers.GUNICORN_CONF, "gunicorn.conf.py", "exec"), scope)
    assert scope["keepalive"] > 90
