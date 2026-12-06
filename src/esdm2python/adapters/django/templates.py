"""Fixed (model-independent) files of the Django app, shared by both event stores.

These carry no per-model variation, so they are stored verbatim rather than
built from the model. Emitters for the model-driven files live in `adapter.py`.
Stored with single-quoted triple strings because the emitted code itself uses
double-quoted docstrings.
"""

from __future__ import annotations

WSGI = '''import os

from django.core.wsgi import get_wsgi_application
from django.urls import get_resolver

from shared import otel

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
otel.register()

application = get_wsgi_application()

# Django imports the URLconf (every view and the store client) on a worker's first request:
# about half a second each, so a burst onto fresh workers waited on it. Each worker pays it at boot.
get_resolver().url_patterns
'''


MANAGE = '''#!/usr/bin/env python
import os
import sys


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
'''


CORS = '''"""Dev-stack CORS (0004 §5): let a domain console on another origin drive the
whole surface: domain routes and `/_dev/*`. Restrict or drop in production."""

from __future__ import annotations

from django.http import HttpResponse


class CorsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method == "OPTIONS":
            response = HttpResponse(status=204)
        else:
            response = self.get_response(request)
        response["Access-Control-Allow-Origin"] = "*"
        response["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response["Access-Control-Allow-Headers"] = "Content-Type"
        return response
'''


DEV_URLS = '''from django.urls import path

from dev import views

urlpatterns = [
    path("catalog", views.dev_catalog, name="dev_catalog"),
    path("bpmn", views.dev_bpmn, name="dev_bpmn"),
    path("events", views.dev_events, name="dev_events"),
]
'''


CONFTEST = '''import sys
from pathlib import Path

# make the app packages (tasks, shared, ...) importable when running pytest
sys.path.insert(0, str(Path(__file__).resolve().parent))
'''


PYTEST_INI = '''[pytest]
testpaths = tests
'''


ERRORS = '''"""The 0004 error envelope and its codes (proposal 1001 M4): one constructor per code, the
predicates every reaction asks (`is_transient`, `is_refusal`, `is_misconfigured`) and `to_http`."""

from __future__ import annotations


class DomainViolation(RuntimeError):
    """Base for domain-rule violations (state machine + guards)."""

    error_code = "DOMAIN_VIOLATION"

    def details(self) -> dict:
        return {"errorCode": self.error_code}


class IllegalTransition(DomainViolation):
    """A command was issued from a state the aggregate does not admit it from (0001)."""

    error_code = "ILLEGAL_TRANSITION"

    def __init__(self, command: str, state: str) -> None:
        self.command = command
        self.state = state or "undefined"
        super().__init__(f'{command} is not allowed while "{self.state}"')

    def details(self) -> dict:
        return {"errorCode": self.error_code, "command": self.command}


class GuardViolation(DomainViolation):
    """A command precondition (FEEL guard) was not met (0002)."""

    error_code = "GUARD_VIOLATION"

    def __init__(self, command: str, requirement: str) -> None:
        self.command = command
        self.requirement = requirement
        super().__init__(f"{command} requires: {requirement}")

    def details(self) -> dict:
        return {"errorCode": self.error_code, "command": self.command}


class ConcurrencyConflict(DomainViolation):
    """Another write moved the subject between this command's read and its append, MUTATE_ATTEMPTS times."""

    error_code = "CONCURRENCY_CONFLICT"

    def __init__(self, command: str) -> None:
        self.command = command
        super().__init__(f"{command} lost 3 concurrent writes")

    def details(self) -> dict:
        return {"errorCode": self.error_code, "command": self.command}


class SubjectNotPristine(DomainViolation):
    """A create on a subject that already has events: the family answer on every store."""

    error_code = "SUBJECT_NOT_PRISTINE"

    def __init__(self, subject: str) -> None:
        self.subject = subject
        super().__init__(f"Subject {subject} already has events")


class InvalidId(DomainViolation):
    """An identity the event store cannot hold as a subject: refused before anything is stored."""

    error_code = "INVALID_ID"
    status = 400

    def __init__(self, identity: str) -> None:
        self.identity = identity
        super().__init__("The id may only hold letters, digits, _ and -")


class EventSchemaMismatch(DomainViolation):
    """An event payload its own readers would refuse: refused before anything is stored."""

    error_code = "SCHEMA_MISMATCH"
    status = 400

    def __init__(self, event_type: str, where: str) -> None:
        self.event_type = event_type
        super().__init__(f"{event_type}: {where}")


def subject_not_pristine(subject: str) -> SubjectNotPristine:
    return SubjectNotPristine(subject)


def concurrency_conflict(command: str) -> ConcurrencyConflict:
    return ConcurrencyConflict(command)


def illegal_transition(command: str, state: str | None) -> IllegalTransition:
    return IllegalTransition(command, state or "undefined")


def guard_violation(command: str, requirement: str) -> GuardViolation:
    return GuardViolation(command, requirement)


def invalid_id(identity: str) -> InvalidId:
    return InvalidId(identity)


def invalid_input(field: str, message: str):
    from shared.inputs import BadInput

    return BadInput(field, message)


def is_transient(error: BaseException) -> bool:
    """A lost race or an unreachable store: a later attempt gets past it."""
    from shared import subscriptions

    return subscriptions.classify(error) == subscriptions.TRANSIENT


def is_refusal(error: BaseException) -> bool:
    """The domain said no: final, the reaction is done."""
    from shared import subscriptions

    return subscriptions.classify(error) == subscriptions.REFUSAL


def is_misconfigured(error: BaseException) -> bool:
    """A store refused this app's settings (1002 §11): never transient."""
    from shared import subscriptions

    return subscriptions.configuration(error)


def to_http(error: BaseException, command: str) -> tuple[int, dict] | None:
    """The status and 0004 body of a refusal, None for an error that is no answer of the domain."""
    from shared.inputs import BadInput

    if isinstance(error, BadInput):
        return 400, error.body(command)
    if isinstance(error, DomainViolation):
        kind = "INVALID_INPUT" if getattr(error, "status", 409) == 400 else "CONFLICT"
        return getattr(error, "status", 409), {"error": kind, "message": str(error), "details": error.details()}
    from shared.cursor import rule

    # a store that cannot answer in time fails the request as unavailable, never as a bare 500 (1002 section 10)
    if rule.is_transient(error):
        return 503, {"error": "SERVICE_UNAVAILABLE", "message": "a store gave no answer in time: " + rule.describe(error),
                     "details": {"errorCode": "STORE_UNAVAILABLE"}}
    return None


class JsonErrors:
    """Middleware: an error no route answers is still a JSON answer in the 0004 envelope, never an HTML page."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request, exception):
        import logging

        from django.http import JsonResponse

        answer = to_http(exception, request.path.rstrip("/").rsplit("/", 1)[-1])
        if answer is None:
            logging.getLogger("django.request").critical("Unanswered error on %s", request.path, exc_info=exception)
            answer = 500, {"error": "INTERNAL_SERVER_ERROR", "message": "Internal server error",
                           "details": {"errorCode": "INTERNAL_SERVER_ERROR"}}
        return JsonResponse(answer[1], status=answer[0])
'''

MONGO = '''"""The read store (proposal 1001 M13): MongoDB for every read model (`rm_*`), the subscriptions'
cursors and statuses, the process instances and the inbound call log. A row write carries the
position of its event and lands only on an older row, so an event handled again changes nothing."""

from __future__ import annotations

import json
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol

from pymongo import MongoClient, UpdateOne
from pymongo.errors import DuplicateKeyError


class RowReader(Protocol):
    """The part of a MongoDB collection the queries read."""

    def find(self, filter: dict, projection: dict | None = None, **options: Any) -> Any: ...

    def distinct(self, key: str, filter: dict | None = None) -> list: ...

    def aggregate(self, pipeline: list[dict]) -> Any: ...


class RowWriter(Protocol):
    """The part of a MongoDB collection the projections write."""

    def update_one(self, filter: dict, update: dict, upsert: bool = False) -> Any: ...

    def delete_one(self, filter: dict) -> Any: ...

    def create_index(self, keys: Any, **options: Any) -> Any: ...

# the MongoDB database of every read row, cursor, status and process instance, on both roles
READ_DATABASE = "app"
_client: MongoClient | None = None


def get_db():
    global _client
    if _client is None:
        # a store that does not answer fails a call within 10 s, so the caller's rule decides
        _client = MongoClient(os.environ.get("MONGO_URL", "mongodb://readstore:27017"), serverSelectionTimeoutMS=10_000,
                              maxPoolSize=100)
    return _client[os.environ.get("MONGO_DB", READ_DATABASE)]


def probe() -> None:
    """A real authenticated call on the app's database (a ping needs no credentials)."""
    get_db().list_collection_names()


def _older(key: dict, position: int) -> dict:
    return {**key, "$or": [{"_position": {"$exists": False}}, {"_position": {"$lt": position}}]}


def upsert(collection: RowWriter, key: dict, row: dict, position: int, create: bool = True) -> bool:
    """Write `row` into the row `key` for the event at `position`, creating it when `create`.
    True when it landed; False when the row holds this event or a later one (or is missing)."""
    try:
        result = collection.update_one(_older(key, position), {"$set": {**row, "_position": position}}, upsert=create)
    except DuplicateKeyError:  # the row exists with this event or a later one
        return False
    return result.matched_count > 0 or result.upserted_id is not None


def delete(collection: RowWriter, key: dict, position: int) -> bool:
    """Delete the row `key` for the event at `position`; True when it was there and older."""
    return collection.delete_one(_older(key, position)).deleted_count > 0


def ensure_indexes(collection: RowWriter, indexes: list) -> None:
    """Create each (keys, options) index; one that exists already is left as it is."""
    for keys, options in indexes:
        collection.create_index(keys, **options)
'''

# The query runtime's store over a read-model collection (1001 M13 `find`, `page`, `distinct`).
MONGO_ROWS = '''

# A searched read model keeps each row's words in `_words` (and branch words in `_branch`),
# both multikey-indexed, so a search loads only the rows storing a match for every query word;
# `_spellings` holds each word with its search field and spelling, which slim candidates read.
WORDS = "_words"
BRANCH = "_branch"
SPELLINGS = "_spellings"
# the facet counts of one request are independent reads: they run at once
_FACET_READS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="facet-read")


class Rows:
    """One read-model collection as the store of the query runtime (`shared.query.run_store`)."""

    def __init__(self, collection: RowReader, projection: dict, branches: bool = False, order: dict | None = None) -> None:
        self.collection = collection
        self.projection = projection
        self.branches = branches
        self.order = order or {}  # field -> the stored fields it sorts by (a text: sort copy, then text)

    def page(self, filters, order, offset: int, limit: int) -> tuple[list[dict], int] | None:
        """One page in the runtime's order, cut and counted by Mongo (strings compare by their
        bytes, a missing value first ascending and last descending, as the runtime puts them)."""
        sort: dict[str, int] = {}
        for field, descending, kind in order:
            attrs = self.order.get(field)
            if not attrs or (kind == "text") != (len(attrs) == 2):
                return None
            sort.update((attr, -1 if descending else 1) for attr in attrs)
        cut = ([{"$sort": sort}] if sort else []) + [{"$skip": _int64(offset)}, {"$limit": _int64(limit)}, {"$project": self.projection}]
        # one read for the page and the count: a row landing between two reads would sit in only one
        return _paged(self.collection.aggregate([{"$match": self._query(None, filters)}, {"$facet": {"rows": cut, "total": [{"$count": "n"}]}}]))

    def distinct(self, field: str) -> set[str]:
        # an index scan answers null for a row not indexed yet
        return {w for w in self.collection.distinct(field) if isinstance(w, str)}

    def vocabulary(self) -> tuple[frozenset[str], frozenset[str]]:
        """Every stored word (the vocabulary collection's copy) and every stored branch word. The same
        object comes back while neither changed, so the runtime cuts a repeated query once."""
        branch = _FACET_READS.submit(self.distinct, BRANCH) if self.branches else None
        words = vocabulary_words(vocabulary_of(self.collection))
        branch_words = frozenset(branch.result()) if branch is not None else frozenset()
        with _VOCABULARY_LOCK:
            held = _CORPORA.get(self.collection.full_name)
            if held is not None and held[0] is words and held[1] == branch_words:
                return held
            corpus = _CORPORA[self.collection.full_name] = (words, branch_words)
            return corpus

    def find(self, words: list[list[str]] | None, filters: list[tuple[str, str, object]]) -> list[dict]:
        return list(self.collection.find(self._query(words, filters), self.projection))

    def candidates(self, words: list[list[str]], filters, fields) -> list[dict]:
        """The rows storing a word of each group, slim, each with the words of `words` it stores
        per search field: Mongo drops the other words before they leave the store."""
        from shared.query import Candidate

        wanted = sorted({w for group in words for w in group})
        projection = {"_id": 0, **{field: 1 for field in fields}}
        projection[SPELLINGS] = {"$filter": {"input": {"$ifNull": ["$" + SPELLINGS, []]}, "cond": {"$in": ["$$this.w", wanted]}}}
        out = []
        for row in self.collection.find(self._query(words, filters), projection):
            spellings: dict[str, tuple[set[str], set[str]]] = {}
            for entry in row.pop(SPELLINGS):
                spellings.setdefault(entry["f"], (set(), set()))[1 if entry["s"] else 0].add(entry["w"])
            out.append(Candidate(row, spellings))
        return out

    def facets(self, groups: dict[str, list]) -> dict[str, dict[str, int]]:
        """Per facet field the rows its filters admit that hold each string value, each row once."""
        def count(field: str, filters: list) -> dict[str, int]:
            path = "$" + field
            values = {"$cond": [{"$isArray": path}, {"$setUnion": [path, []]}, [path]]}
            counted = self.collection.aggregate([
                {"$match": self._query(None, filters)},
                {"$project": {"_id": 0, "v": values}},
                {"$unwind": "$v"},
                {"$match": {"v": {"$type": "string"}}},
                {"$group": {"_id": "$v", "n": {"$sum": 1}}},
            ])
            return {doc["_id"]: doc["n"] for doc in counted}

        running = {field: _FACET_READS.submit(count, field, filters) for field, filters in groups.items()}
        return {field: future.result() for field, future in running.items()}

    def unplaced(self, filters, geo: tuple[str, str]) -> bool:
        """Whether a row the filters admit lacks a numeric point."""
        query = self._query(None, filters)
        lat, lng = geo
        unreadable = {"$or": [{lat: {"$not": {"$type": "number"}}}, {lng: {"$not": {"$type": "number"}}}]}
        return self.collection.find_one({"$and": [query, unreadable]} if query else unreadable, {"_id": 1}) is not None

    def nearest(self, filters, geo: tuple[str, str], point: tuple[float, float], offset: int, limit: int):
        """Every row within NEAR_MARGIN_M of the (offset + limit)-th nearest by Mongo's distance, and the
        count of rows the filters admit."""
        from shared.query import NEAR_MARGIN_M

        lat, lng = geo
        whole = {"documents": ["unbounded", "unbounded"]}
        # every row learns the count and the (offset + limit)-th distance (the least shifted one,
        # whatever order ties take), so one read answers both
        cut = {"$or": [{"$eq": ["$_reach", None]}, {"$lte": ["$_distance", {"$add": ["$_reach", NEAR_MARGIN_M]}]}]}
        excluding = all(v == 0 for v in self.projection.values())
        hidden = {**self.projection, "_distance": 0, "_reach": 0, "_count": 0} if excluding else self.projection
        return _paged(self.collection.aggregate([
            {"$match": self._query(None, filters)},
            {"$addFields": {"_distance": _distance("$" + lat, "$" + lng, point)}},
            {"$setWindowFields": {"sortBy": {"_distance": 1}, "output": {
                "_count": {"$count": {}, "window": whole},
                "_reach": {"$shift": {"output": "$_distance", "by": min(offset + limit - 1, 2**31 - 1)}},  # Mongo shifts by an int32 at most
            }}},
            {"$setWindowFields": {"sortBy": {"_distance": 1}, "output": {"_reach": {"$min": "$_reach", "window": whole}}}},
            {"$facet": {
                "rows": [{"$match": {"$expr": {"$and": [{"$gt": ["$_count", _int64(offset)]}, cut]}}}, {"$project": hidden}],
                "total": [{"$count": "n"}],
            }},
        ]))

    @staticmethod
    def _query(words, filters) -> dict:
        parts: list[dict] = [{WORDS: {"$in": group}} for group in words or []]
        for op, field, value in filters:
            # on an array field `$eq` matches an element: `has`; `$in` one of the values: `any`
            parts.append({field: {"$in": list(value)} if op in ("in", "any") else {"$eq": value}})
        return {"$and": parts} if len(parts) > 1 else parts[0] if parts else {}


def _int64(n: int) -> int:
    # a page far past the end asks for an offset no BSON integer holds; past the end is past the end
    return min(n, 2**63 - 1)


def _paged(answer) -> tuple[list[dict], int]:
    (found,) = answer
    return found["rows"], found["total"][0]["n"] if found["total"] else 0


def _distance(lat, lng, point: tuple[float, float]) -> dict:
    """The runtime's haversine as a Mongo expression; NEAR_MARGIN_M covers its last bits."""
    from shared.query import EARTH_RADIUS_M

    p1, p2 = {"$degreesToRadians": float(point[0])}, {"$degreesToRadians": lat}
    half_dp = {"$divide": [{"$subtract": [p2, p1]}, 2]}
    half_dl = {"$divide": [{"$degreesToRadians": {"$subtract": [lng, float(point[1])]}}, 2]}
    a = {"$add": [
        {"$pow": [{"$sin": half_dp}, 2]},
        {"$multiply": [{"$cos": p1}, {"$cos": p2}, {"$pow": [{"$sin": half_dl}, 2]}]},
    ]}
    return {"$multiply": [2 * EARTH_RADIUS_M, {"$asin": {"$sqrt": {"$min": [1.0, a]}}}]}


def sort_missing(collection, keys: dict[str, str]) -> None:
    """Rows projected before their read model kept sort copies get them now."""
    from shared.query import sort_value

    for field, sort_key in keys.items():
        for row in collection.find({sort_key: {"$exists": False}}, {"_id": 1, field: 1}):
            collection.update_one({"_id": row["_id"]}, {"$set": {sort_key: sort_value(row.get(field))}})


def words_of(search: dict, row: dict) -> dict:
    """The words a row keeps for search, as fields to set on it."""
    from shared.query import reindex

    indexed = reindex(row, search)
    return {name: indexed[name] for name in (WORDS, BRANCH, SPELLINGS)}


def index_words(collection, key_field: str, key, search: dict) -> None:
    """Rewrite one row's words after the projector changed it."""
    row = collection.find_one({key_field: key})
    if row is not None:
        hidden = words_of(search, row)
        write_words(collection, vocabulary_of(collection), _row_key({key_field: key}), row,
                    lambda: collection.update_one({"_id": row["_id"]}, {"$set": hidden}),
                    lambda: collection.find_one({"_id": row["_id"]}, {WORDS: 1}))


def index_missing(collection, key_field: str, search: dict) -> None:
    """Rows projected before their read model kept words, or each word's field, get them now."""
    stale = {"$or": [{WORDS: {"$exists": False}}, {SPELLINGS: {"$exists": False}}]}
    for row in collection.find(stale, {key_field: 1}):
        index_words(collection, key_field, row[key_field], search)


# --- the vocabulary of a search index (0009): the words its rows hold, one document per word ---

# a word is a string, so the version document can never be taken for one
VERSION_ID = 0
WORD_DOCS = {"_id": {"$type": "string"}}
_VOCABULARY_LOCK = threading.Lock()
# per vocabulary: the words each row with an unsettled write gave up, and whether the word set changed
_OPEN: dict[str, dict[str, set[str]]] = {}
_CHANGED: dict[str, bool] = {}
# per vocabulary the copy a search reads, kept until the version moves: (version, words)
_COPIES: dict[str, tuple[int, frozenset[str]]] = {}
_CORPORA: dict[str, tuple[frozenset[str], frozenset[str]]] = {}


def vocabulary_of(collection):
    """The words the rows of a searched read model hold: the search reads it instead of every row's words."""
    return collection.database[collection.name + "_vocabulary"]


def _row_key(key: dict) -> str:
    return json.dumps(key, sort_keys=True, default=str)


def _stored_words(hidden: dict | None) -> set[str]:
    return {str(w) for w in (hidden or {}).get(WORDS) or []}


def _mark_changed(vocabulary) -> None:
    with _VOCABULARY_LOCK:
        _CHANGED[vocabulary.full_name] = True


def _announce(vocabulary) -> None:
    """Moves the version after a change of the word set, so every reader drops its copy."""
    with _VOCABULARY_LOCK:
        if not _CHANGED.get(vocabulary.full_name):
            return
        _CHANGED[vocabulary.full_name] = False
    try:
        vocabulary.update_one({"_id": VERSION_ID}, {"$inc": {"version": 1}}, upsert=True)
    except BaseException:
        _mark_changed(vocabulary)
        raise


def _add_words(vocabulary, words: list[str]) -> None:
    # called by the lane that just wrote the row holding the words; it also clears the mark of a
    # drop in flight, which then finds its mark gone and keeps the word
    if not words:
        return
    added = None
    try:
        added = vocabulary.bulk_write([UpdateOne({"_id": w}, {"$unset": {"leaving": ""}}, upsert=True) for w in words],
                                      ordered=False).upserted_count
    finally:
        if added != 0:  # an answer that never came may have added words all the same
            _mark_changed(vocabulary)


def _drop_word(rows, vocabulary, word: str) -> None:
    """Drops a word no row holds any more. A row that takes the word in between clears the mark and keeps it."""
    def held() -> bool:
        return rows.find_one({WORDS: word}, {"_id": 1}) is not None

    if held():
        return
    mark = uuid.uuid4().hex
    if vocabulary.update_one({"_id": word}, {"$set": {"leaving": mark}}).matched_count == 0 or held():
        return
    dropped = None
    try:
        dropped = vocabulary.delete_one({"_id": word, "leaving": mark}).deleted_count
    finally:
        if dropped != 0:
            _mark_changed(vocabulary)


def _drop_words(rows, vocabulary, words: list[str]) -> None:
    # every drop runs to its end before a failure is told, so a retry never meets one still in flight
    failed: BaseException | None = None
    for word in words:
        try:
            _drop_word(rows, vocabulary, word)
        except Exception as error:
            failed = failed or error
    if failed is not None:
        raise failed


def write_words(rows, vocabulary, row_key: str, before: dict | None, write, stored) -> None:
    """One write of a row's stored words: `before` is its hidden fields (None without a row), `write`
    changes the row in one step and `stored` reads the row back. The vocabulary gains and loses
    words by what the row then holds."""
    old = _stored_words(before)
    with _VOCABULARY_LOCK:
        open_rows = _OPEN.setdefault(vocabulary.full_name, {})
        # an entry still open is a failed attempt: its write may have landed, so every word settles again
        retried = open_rows.get(row_key)
        lost = set(retried or ()) | old
        open_rows[row_key] = lost
    write()
    # a write the position guard refused leaves the row as it was, so the words come from the row
    now = _stored_words(stored())
    _add_words(vocabulary, sorted(w for w in now if retried is not None or w not in old))
    _drop_words(rows, vocabulary, sorted(w for w in lost if w not in now))
    with _VOCABULARY_LOCK:
        _OPEN[vocabulary.full_name].pop(row_key, None)
    _announce(vocabulary)


def write_row_words(rows, key: dict, write) -> None:
    """Writes a row and settles the vocabulary with the words the row then holds."""
    def stored() -> dict | None:
        return rows.find_one(key, {WORDS: 1})

    write_words(rows, vocabulary_of(rows), _row_key(key), stored(), write, stored)


def reconcile_words(rows) -> None:
    """Makes the vocabulary equal to the words the rows hold; run at start, before the projections write."""
    vocabulary = vocabulary_of(rows)
    held = {w for w in rows.distinct(WORDS) if isinstance(w, str)}
    known = [str(d["_id"]) for d in vocabulary.find(WORD_DOCS, {"_id": 1})]
    kept = set(known)
    missing = sorted(held - kept)
    for i in range(0, len(missing), 1000):
        _add_words(vocabulary, missing[i:i + 1000])
    stale = [w for w in known if w not in held]
    for i in range(0, len(stale), 16):
        _drop_words(rows, vocabulary, stale[i:i + 16])
    _mark_changed(vocabulary)
    _announce(vocabulary)


def vocabulary_words(vocabulary) -> frozenset[str]:
    """The words of a vocabulary, from the copy this process keeps until the version moves."""
    # the version is read before the words: a change after that read moves it again, so a copy is never kept too long
    version = int((vocabulary.find_one({"_id": VERSION_ID}) or {}).get("version", 0))
    with _VOCABULARY_LOCK:
        hit = _COPIES.get(vocabulary.full_name)
    if hit is not None and hit[0] == version:
        return hit[1]
    words = frozenset(str(d["_id"]) for d in vocabulary.find(WORD_DOCS, {"_id": 1}))
    with _VOCABULARY_LOCK:
        _COPIES[vocabulary.full_name] = (version, words)
    return words
'''

DEV_VIEWS_TAIL = '''
_LIMIT = 50


def dev_catalog(request):
    from shared.listening import all_up

    if not all_up():  # the readiness signal: clients connecting now would pile onto the first processes
        return HttpResponse(status=503)
    return HttpResponse((_HERE / "catalog.json").read_bytes(), content_type="application/json")


def dev_bpmn(request):
    return HttpResponse((_HERE / "source.bpmn").read_bytes(), content_type="application/xml")


def dev_events(request):
    rows: list[dict] = []
    for event in store.recent(_LIMIT):  # newest first (0004 §4)
        segments = [s for s in event.subject.split("/") if s]
        aggregate, name = _EVENTS.get(event.type, (segments[0] if segments else "", event.type))
        rows.append({
            "id": event.id,
            "aggregate": aggregate,
            "aggregate_id": segments[-1] if segments else "",
            "playhead": event.playhead,  # None where the store keeps no per-subject playhead
            "event": name,
            "payload": event.data,
            "recorded_on": event.time.isoformat(),
        })
    return JsonResponse(rows, safe=False)'''

VIEWS_HELPERS = '''def _payload(request):
    """The parsed command body; a body that is not JSON is refused before the router (INVALID_BODY)."""
    try:
        return json.loads(request.body.decode())
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise inputs.BadBody() from None


def _command(request, message_type: str, run):
    """A command routed with its body: the typed reads in `run` refuse inside the router."""
    data = _payload(request)
    return otel.route("commandRouter", message_type, lambda: run(inputs.body(data)))


def _run(app, fn, command):
    """Execute a command and map domain outcomes to HTTP (the 0004 envelope)."""
    try:
        return fn()
    except Exception as error:
        answer = to_http(error, command)
        if answer is None:
            raise
        return JsonResponse(answer[1], status=answer[0])'''

# 1001 M2: the one place commands are written, over the event store port.
WRITE = '''"""Command handling (proposal 1001 M2): `create`, `mutate` and `mutate_checked` over the
event store port. A mutate's decision holds only on the subject version it read: a write in
between means loading and deciding again, at most MUTATE_ATTEMPTS times. A command a reaction sends
carries its cause, so handled again it finds its effect already stored and writes nothing."""

from __future__ import annotations

import random
import re
import time

from shared import reaction, store
from shared.errors import ConcurrencyConflict, IllegalTransition, InvalidId, SubjectNotPristine

MUTATE_ATTEMPTS = 3
# the subject segment alphabet EventSourcingDB accepts, one alphabet on every target
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def backoff(attempt: int) -> float:
    """A jittered pause before deciding again, so racing writers do not collide in lockstep."""
    return (attempt * 5 + random.randrange(10)) / 1000


def assert_safe_id(identity: str) -> None:
    if not _SAFE_ID.match(str(identity)):
        raise InvalidId(str(identity))


def minted_id() -> str:
    return reaction.minted_id()


def replayed(loaded) -> bool:
    """Whether the reaction in flight already wrote one of the subject's events."""
    cause = reaction.cause()
    return cause is not None and cause in loaded.causations


def create(command: str, subject: str, events: list, result):
    """Append to a subject without events; a taken subject answers SUBJECT_NOT_PRISTINE,
    unless the reaction in flight took it itself (then the first answer stands)."""
    assert_safe_id(subject.rsplit("/", 1)[-1])
    try:
        store.append(subject, events, [store.is_subject_pristine(subject)], causation=reaction.cause())
    except store.PreconditionFailed:
        if replayed(store.load(subject)):
            return result
        raise SubjectNotPristine(subject) from None
    return result


def _loaded(command: str, subject: str, creates: bool):
    loaded = store.load(subject)
    if replayed(loaded):
        return None
    if creates and loaded.version is not None:
        raise SubjectNotPristine(subject)
    if not creates and loaded.version is None:
        raise IllegalTransition(command, "undefined")
    return loaded


def mutate(command: str, subject: str, fold, decide) -> None:
    """Load, fold, decide and append on the version read; CONCURRENCY_CONFLICT after MUTATE_ATTEMPTS lost races."""
    for attempt in range(1, MUTATE_ATTEMPTS + 1):
        loaded = _loaded(command, subject, False)
        if loaded is None:
            return  # a replayed reaction: its event is on the subject
        events = decide(fold(loaded.events))
        try:
            store.append(subject, events, [store.is_subject_on_version(subject, loaded.version)], causation=reaction.cause())
            return
        except store.PreconditionFailed:
            if attempt < MUTATE_ATTEMPTS:
                time.sleep(backoff(attempt))
    raise ConcurrencyConflict(command)
'''

# Emitted into shared/write.py when the model has dynamic consistency boundaries (0007).
WRITE_CHECKED = '''

def mutate_checked(command: str, subject: str, fold, decide, creates: bool = False, result=None):
    """`mutate` (or a create) that also keeps every boundary the new events touch (0007 §4):
    each instance gives the append a store guard (1001 M15); a lost race decides again."""
    from shared import boundaries

    lost = None
    for attempt in range(1, MUTATE_ATTEMPTS + 1):
        loaded = _loaded(command, subject, creates)
        if loaded is None:
            return result
        events = decide(fold(loaded.events))
        new = [(boundaries.EVENT_TYPES.get(e.type, e.type), e.data) for e in events]
        checks = boundaries.plan(new)
        preconditions = [store.is_subject_pristine(subject) if creates else store.is_subject_on_version(subject, loaded.version)]
        for boundary, keys in checks:
            preconditions.append(store.guard(boundary, keys, _judge(command, boundary, keys, new),
                                             boundaries.selector(boundary, keys)))
        try:
            store.append(subject, events, preconditions, causation=reaction.cause())
            return result
        except store.PreconditionFailed as failed:
            if failed.which is not None and failed.which > 0:
                lost = checks[failed.which - 1][0]
            elif creates and store.load(subject).version is not None:
                raise SubjectNotPristine(subject) from None
            if attempt < MUTATE_ATTEMPTS:
                time.sleep(backoff(attempt))
    if lost is not None:
        raise boundaries.refuse(command, lost)
    raise ConcurrencyConflict(command)


def _judge(command: str, boundary: dict, keys: dict, new: list):
    from shared import boundaries

    def judge(stored: list) -> None:
        history = [(boundaries.EVENT_TYPES.get(kind, kind), payload) for kind, payload in stored]
        boundaries.check(command, boundary, keys, history, new)

    return judge
'''

# __IMPORTS__, __SENDERS__, __NAMES__, __IDS__ are filled per model
WORKERS = """\"\"\"The worker side of the app (proposal 1001 M11, M16): process managers (0006) over their
instance store in MongoDB (`pm_<manager>`, inbox `pm_<manager>_inbox`), and the event handlers
that call external systems (0010). Runs in the worker role, after the commit, never inside a
request's write.\"\"\"

from __future__ import annotations

import contextlib
import datetime as dt
import threading
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from shared import feed, keyed, pm_engine, reaction
from shared.errors import is_refusal
from shared.events import decoded
from shared.mongo import get_db
from shared.runtime import get_app

__IMPORTS__

# CloudEvents type -> ESDM event name
EVENT_NAMES = {
__NAMES__
}
EVENT_TYPES = {name: kind for kind, name in EVENT_NAMES.items()}

SENDERS = {
__SENDERS__
}

IDS = __IDS__

# one step of an instance at a time: its timer firing, event step and dispatch never interleave,
# also across the worker's processes (a lease row in `pm_locks`, given up after LEASE seconds)
_LOCKS = [threading.Lock() for _ in range(256)]
LEASE = 30.0
# instances send their outbox side by side, at most MAX_DISPATCHES at once across the worker's
# process managers; one instance's commands stay in order
MAX_DISPATCHES = 8
_SENDING = ThreadPoolExecutor(max_workers=MAX_DISPATCHES, thread_name_prefix="dispatch")
# the engine's safety poll; between polls a wake fires at the earliest due timer
TICK_MS = 250
# set by every instance save in this process: a commit can bring the earliest due time forward
WOKEN = threading.Event()
_INDEXED: set[str] = set()


@contextlib.contextmanager
def instance_lock(key: str):
    with _LOCKS[zlib.crc32(key.encode()) % len(_LOCKS)]:
        leases, token, wait = get_db()["pm_locks"], uuid.uuid4().hex, 0.002
        while True:
            now = time.time()
            try:  # a held lease matches nothing, so the upsert collides with it
                leases.update_one({"_id": key, "until": {"$lt": now}},
                                  {"$set": {"until": now + LEASE, "token": token}}, upsert=True)
                break
            except DuplicateKeyError:
                time.sleep(wait)
                wait = min(wait * 2, 0.05)
        try:
            yield
        finally:
            leases.delete_one({"_id": key, "token": token})


def collection(manager: str) -> str:
    return "pm_" + manager.replace("-", "_")


LIVE = pm_engine.LIVE


class InstanceStore:
    \"\"\"One process manager's instances (1001 M11): every lane writes only its own fields with one
    update, never the whole document; the inbox of a halted instance is its own collection.\"\"\"

    def __init__(self, manager: str) -> None:
        self.manager = manager

    @property
    def rows(self):
        self._index()
        return get_db()[collection(self.manager)]

    @property
    def inbox(self):
        self._index()
        return get_db()[collection(self.manager) + "_inbox"]

    def _index(self) -> None:
        \"\"\"Indexes once per process; instances an older app kept in `pm_instances` move over.\"\"\"
        if self.manager in _INDEXED:
            return
        _INDEXED.add(self.manager)
        rows, inbox = get_db()[collection(self.manager)], get_db()[collection(self.manager) + "_inbox"]
        try:
            self._prepare(rows, inbox)
        except Exception:
            _INDEXED.discard(self.manager)
            raise

    def _prepare(self, rows, inbox) -> None:
        rows.create_index([("nextDue", 1)])
        rows.create_index([("halted", 1)], partialFilterExpression={"halted": {"$type": "object"}})
        rows.create_index([("halted", 1)], partialFilterExpression={"outbox.0": {"$exists": True}},
                          name="halted_with_outbox")
        rows.create_index([("parked", 1)], partialFilterExpression={"parked": True}, name="parked_true")
        inbox.create_index([("instance", 1), ("position", 1)])
        # documents this engine wrote before section 7 (or without nextDue) are rewritten once
        older = {"$or": [{"nextDue": {"$exists": False}}, {"manager": {"$exists": True}},
                         {"pending": {"$exists": True}}, {"next_due": {"$exists": True}},
                         {"outbox.strikes": {"$exists": True}}, {"parked": {"$type": "number"}}]}
        for row in rows.find(older):
            rows.replace_one({"_id": row["_id"]}, pm_engine.document(pm_engine.stored(row)))
        for row in get_db()["pm_instances"].find({"manager": self.manager}):
            with contextlib.suppress(DuplicateKeyError):
                rows.insert_one(pm_engine.document(pm_engine.stored(row["record"])))
            get_db()["pm_instances"].delete_one({"_id": row["_id"]})

    def load(self, key: str) -> dict | None:
        return pm_engine.stored(self.rows.find_one({"_id": key}))

    def save(self, record: dict) -> None:
        \"\"\"A whole document: for seeding and the migration of older records, never a lane's write.\"\"\"
        doc = pm_engine.document(record)
        self.rows.replace_one({"_id": doc["_id"]}, doc, upsert=True)
        if doc["nextDue"] is not None:
            WOKEN.set()

    def commit(self, record: dict, commands: list, guard) -> bool:
        \"\"\"A step's one guarded update; False when another worker advanced the instance first.\"\"\"
        where, update, upsert = pm_engine.commit_update(record, commands, guard)
        try:
            result = self.rows.update_one(where, update, upsert=upsert)
        except DuplicateKeyError:  # the guarded upsert met the row another worker moved past this event
            return False
        if result.matched_count == 0 and result.upserted_id is None:
            return False
        if update["$set"]["nextDue"] is not None:
            WOKEN.set()
        return True

    def strike(self, record: dict) -> None:
        where, update = pm_engine.strike_update(record)
        self.rows.update_one(where, update, upsert=True)

    def forgive(self, key: str, step: str) -> None:
        self.rows.update_one({"_id": key, "failingStep": step}, {"$unset": {"stepFailures": "", "failingStep": ""}})

    def sent(self, key: str, command_id: str) -> bool:
        return self.rows.update_one({"_id": key, "outbox.id": command_id},
                                    {"$pull": {"outbox": {"id": command_id}}, "$unset": {"failures": ""}}).modified_count > 0

    def fail(self, key: str, command_id: str) -> int | None:
        row = self.rows.find_one_and_update({"_id": key, "outbox.id": command_id, **LIVE}, {"$inc": {"failures": 1}},
                                            projection={"failures": 1}, return_document=ReturnDocument.AFTER)
        return None if row is None else int(row["failures"])

    def halt(self, key: str, halted: dict) -> bool:
        return self.rows.update_one({"_id": key, **LIVE}, {"$set": {"halted": halted}}).modified_count > 0

    def mark_parked(self, key: str) -> None:
        self.rows.update_one({"_id": key}, {"$set": {"parked": True}})

    def unmark_parked(self, key: str) -> None:
        self.rows.update_one({"_id": key}, {"$unset": {"parked": ""}})

    def repair(self, key: str, pull: str | None = None, timers: dict | None = None) -> bool:
        where, update = pm_engine.repair_update(key, pull, timers)
        done = self.rows.update_one(where, update).modified_count > 0
        if done and timers is not None and update["$set"]["nextDue"] is not None:
            WOKEN.set()
        return done

    def earliest_due(self) -> dt.datetime | None:
        row = self.rows.find_one({"nextDue": {"$ne": None}}, {"nextDue": 1}, sort=[("nextDue", 1)])
        return None if row is None else pm_engine._parse(row["nextDue"])

    def due(self, now) -> list[dict]:
        found = self.rows.find({"nextDue": {"$ne": None, "$lte": pm_engine._iso(now)}}).sort("nextDue", 1)
        return [pm_engine.stored(r) for r in found]

    def with_outbox(self) -> list[dict]:
        return [pm_engine.stored(r) for r in self.rows.find({"outbox.0": {"$exists": True}, **LIVE})]

    def with_parked(self) -> list[dict]:
        return [pm_engine.stored(r) for r in self.rows.find({"parked": True, **LIVE, "outbox.0": {"$exists": False}})]

    def halted(self, limit: int | None = None) -> list[dict]:
        # an older release stored `true` or the bare error text
        found = self.rows.find({"halted": {"$nin": [None, False, ""]}}).sort("_id", 1)
        return [pm_engine.stored(r) for r in (found if limit is None else found.limit(limit))]

    def park(self, key: str, event: dict) -> bool:
        \"\"\"Keep an event for the instance; False when it is kept already.\"\"\"
        event_id = str(event.get("id", event["position"]))
        try:
            self.inbox.insert_one({"_id": f"{key}:{event_id}", "instance": key, "position": event["position"],
                                   "event": event})
            return True
        except DuplicateKeyError:
            return False

    def parked(self, key: str) -> list[dict]:
        return [row["event"] for row in self.inbox.find({"instance": key}).sort("position", 1)]

    def unpark(self, key: str, position: int) -> bool:
        return self.inbox.delete_one({"instance": key, "position": position}).deleted_count > 0


def send(entry: dict) -> str:
    \"\"\"Dispatch one command through the same application service as an HTTP request (0006 §6).
    A refusal is final; any other failure raises, so the command stays in the outbox.\"\"\"
    sender = SENDERS.get(entry["command"])
    if sender is None:
        return "no such command"
    try:
        with reaction.caused_by(entry["id"]):  # sent again after a crash, it has no second effect
            sender(get_app(), entry["data"])
    except Exception as error:
        if not is_refusal(error):
            raise
        print(f"command {entry['id']} ({entry['command']}) refused: {error}", flush=True)
        return f"{type(error).__name__}: {error}"
    return "accepted"


def _item(event) -> dict:
    return {"id": str(event.id), "position": event.position, "type": event.type,
            "name": EVENT_NAMES.get(event.type, event.type), "data": decoded(event), "time": event.time}


def process_subscription(definition) -> feed.Subscription:
    store = InstanceStore(definition.name)

    def handle(event) -> None:
        item = _item(event)
        instance = pm_engine.key(definition, item)
        if instance is not None:
            with instance_lock(f"{definition.name}:{instance}"):
                pm_engine.handle(definition, store, item)

    def key(event):
        found = pm_engine.key(definition, _item(event))
        return keyed.SKIP if found is None else f"instance:{found}"

    types = frozenset(EVENT_TYPES[name] for name in definition.feed if name in EVENT_TYPES)
    return feed.Subscription(IDS["pm:" + definition.name], types, handle, key)


def handler_subscription(handler: dict) -> feed.Subscription:
    sid = IDS["handler:" + handler["name"]]

    def handle(event) -> None:
        handler["run"](EVENT_NAMES.get(event.type, event.type), decoded(event),
                       lambda index: reaction.causation_id(sid, event.id, index))

    def key(event):
        decoded(event)
        return event.subject

    types = frozenset(EVENT_TYPES[name] for name in handler["events"] if name in EVENT_TYPES)
    # every delivery moves the cursor only past a call that succeeded or halted; a call sent again
    # carries the same idempotency key, so the receiver drops the copy (0010, 1002)
    return feed.Subscription(sid, types, handle, key)


def tick() -> bool:
    \"\"\"One round of timers, outboxes and inboxes; True when it did work, so the next starts sooner.\"\"\"
    busy = False
    for definition in PROCESS_MANAGERS:
        store = InstanceStore(definition.name)

        def guard(key: str, name=definition.name):
            return instance_lock(f"{name}:{key}")

        busy |= pm_engine.fire_due(definition, store, now=dt.datetime.now(dt.timezone.utc), guard=guard, pool=_SENDING)
        # the feed threads step the same instances while a command is out
        busy |= pm_engine.dispatch(definition, store, send, guard=guard, pool=_SENDING, transient=_transient)
        busy |= pm_engine.drain_inbox(definition, store, guard=guard)
    return busy


def earliest_due() -> dt.datetime | None:
    \"\"\"The earliest armed timer over every process manager, None when nothing is armed.\"\"\"
    found = [due for d in PROCESS_MANAGERS if (due := InstanceStore(d.name).earliest_due()) is not None]
    return min(found, default=None)


def _transient(error: BaseException) -> bool:
    from shared.errors import is_transient

    return is_transient(error)


SUBSCRIPTIONS = [process_subscription(d) for d in PROCESS_MANAGERS] + [handler_subscription(h) for h in HANDLERS]


def seen(fingerprint: str) -> dict | None:
    row = get_db()["inbound_calls"].find_one({"_id": fingerprint})
    return row["answer"] if row else None


def remember(fingerprint: str, answer: dict) -> None:
    get_db()["inbound_calls"].update_one({"_id": fingerprint}, {"$setOnInsert": {"answer": answer}}, upsert=True)
"""


OTEL = '''\"\"\"OpenTelemetry under the family's telemetry contract: the server span of every request, a
`router.route` span with the router metrics for every routed command and query (HTTP, policy and
process manager), and one `<store>.writeEvents` span with the store metrics per append. Nothing
else is traced. The SDK is registered only when OTEL_EXPORTER_OTLP_ENDPOINT is set (e.g.
http://lgtm:4318); without it every span and metric is a no-op.\"\"\"

from __future__ import annotations

import contextlib
import contextvars
import functools
import os
import time
import uuid

from opentelemetry import metrics, propagate, trace
from opentelemetry.trace import SpanKind, Status, StatusCode

EXPORT_INTERVAL_MS = 10_000
SERVICE_NAME = "__SERVICE__"
SCOPE = "esdm2python"

tracer = trace.get_tracer(SCOPE)
meter = metrics.get_meter(SCOPE)
_ROUTED = meter.create_counter("router_messages_routed_total", description="Total number of messages routed")
_ROUTING = meter.create_histogram("router_routing_duration_seconds", unit="s",
                                  description="Duration of message routing in seconds")
_STORE_METRICS: dict = {}
_CORRELATION: contextvars.ContextVar = contextvars.ContextVar("correlation", default=None)
# the message being routed on this thread: its handler routes it once, not again
_ROUTING_NOW: contextvars.ContextVar = contextvars.ContextVar("routing", default=None)
_registered = False


def register() -> None:
    \"\"\"Register the SDK once per process; a server worker imports the app after its fork.\"\"\"
    global _registered
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").rstrip("/")
    if _registered or not endpoint:
        return
    _registered = True
    try:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        resource = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME") or SERVICE_NAME})
        spans = TracerProvider(resource=resource)
        spans.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint + "/v1/traces")))
        trace.set_tracer_provider(spans)
        reader = PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=endpoint + "/v1/metrics"),
                                               export_interval_millis=EXPORT_INTERVAL_MS)
        metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))
        print(f"OpenTelemetry SDK registered, exporting to {endpoint}", flush=True)
    except Exception as error:  # telemetry must never take the app down
        print(f"OpenTelemetry setup failed (continuing without): {error}", flush=True)


def failed(span, error: BaseException) -> None:
    span.set_status(Status(StatusCode.ERROR, str(error)))
    span.record_exception(error)


def correlation_id() -> str | None:
    \"\"\"The correlation id of the request or routed message on this thread, None outside one.\"\"\"
    return _CORRELATION.get()


@contextlib.contextmanager
def correlated(correlation: str):
    token = _CORRELATION.set(correlation)
    try:
        yield
    finally:
        _CORRELATION.reset(token)


def route(router: str, message_type: str, handle, *args, **kwargs):
    \"\"\"`handle(*args, **kwargs)` as one routed message: a `router.route` span and the router
    metrics; any error it raises (an input refusal included) is a failed route.\"\"\"
    if _ROUTING_NOW.get() == (router, message_type):
        return handle(*args, **kwargs)
    from shared import reaction

    correlation = correlation_id() or reaction.cause() or str(uuid.uuid4())
    started = time.perf_counter()
    labels = {"router_name": router, "message_type": message_type}
    attributes = {"messaging.system": "nimbusRouter", "messaging.router_name": router,
                  "messaging.operation": "route", "messaging.destination": message_type,
                  "correlation_id": correlation}
    routing = _ROUTING_NOW.set((router, message_type))
    try:
        with (correlated(correlation),
              tracer.start_as_current_span("router.route", kind=SpanKind.INTERNAL, attributes=attributes,
                                           record_exception=False, set_status_on_exception=False) as span):
            try:
                result = handle(*args, **kwargs)
            except BaseException as error:
                _ROUTED.add(1, labels | {"status": "error"})
                _ROUTING.record(time.perf_counter() - started, labels)
                failed(span, error)
                raise
    finally:
        _ROUTING_NOW.reset(routing)
    _ROUTED.add(1, labels | {"status": "success"})
    _ROUTING.record(time.perf_counter() - started, labels)
    return result


def routed(router: str, message_type: str):
    \"\"\"A command method of the application service as one routed message.\"\"\"

    def wrap(handle):
        @functools.wraps(handle)
        def traced(*args, **kwargs):
            return route(router, message_type, handle, *args, **kwargs)

        return traced

    return wrap


def _store_metrics(system: str) -> tuple:
    found = _STORE_METRICS.get(system)
    if found is None:
        found = _STORE_METRICS[system] = (
            meter.create_counter(f"{system}_operation_total", description=f"Total number of {system} operations"),
            meter.create_histogram(f"{system}_operation_duration_seconds", unit="s",
                                   description=f"Duration of {system} operations in seconds"),
            meter.create_histogram(f"{system}_event_size_bytes", unit="By",
                                   description=f"Size of events written to {system} in bytes"))
    return found


@contextlib.contextmanager
def write_events(system: str, sizes: list[int]):
    \"\"\"One append to the event store `system` (`eventsourcingdb`, `postgresql`): a CLIENT span
    `<system>.writeEvents`, failed when the append fails (a lost race too), and the store metrics.\"\"\"
    total, duration, size = _store_metrics(system)
    for bytes_ in sizes:
        size.record(bytes_)
    started, status = time.perf_counter(), "success"
    with tracer.start_as_current_span(f"{system}.writeEvents", kind=SpanKind.CLIENT,
                                      attributes={"db.system": system, "db.operation": "writeEvents"},
                                      record_exception=False, set_status_on_exception=False) as span:
        try:
            yield span
        except BaseException as error:
            status = "error"
            failed(span, error)
            raise
        finally:
            total.add(1, {"operation": "writeEvents", "status": status})
            duration.record(time.perf_counter() - started, {"operation": "writeEvents"})


class Tracing:
    \"\"\"Django middleware: one server span per request, its parent taken from an incoming traceparent.\"\"\"

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        correlation = request.headers.get("x-correlation-id") or str(uuid.uuid4())
        attributes = {"http.method": request.method, "url.path": request.path,
                      "http.target": request.build_absolute_uri(), "correlation_id": correlation}
        with (correlated(correlation),
              tracer.start_as_current_span(f"HTTP {request.method} {request.path}",
                                           context=propagate.extract(request.headers), kind=SpanKind.SERVER,
                                           attributes=attributes, record_exception=False,
                                           set_status_on_exception=False) as span):
            try:
                response = self.get_response(request)
            except BaseException as error:
                failed(span, error)
                raise
            span.set_attribute("http.status_code", response.status_code)
            if response.status_code >= 400:
                span.set_status(Status(StatusCode.ERROR))
            return response
'''
