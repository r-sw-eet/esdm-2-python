"""The rows of the read models (proposal 1001 M13), the same on every target. A write carries the
position of its event and lands only on an older row, so an event handled again changes nothing."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from dataclasses import field as declared

from pymongo import ASCENDING, UpdateOne
from pymongo.errors import DuplicateKeyError, OperationFailure

from .mongo import get_db
from .query import EARTH_RADIUS_M, NEAR_MARGIN_M, Candidate, reindex, sort_value

# A searched read model keeps each row's words in `_words` (and branch words in `_branch`),
# both multikey-indexed, so a search loads only the rows storing a match for every query word;
# `_spellings` holds each word with its search field and spelling, which slim candidates read.
WORDS = "_words"
BRANCH = "_branch"
SPELLINGS = "_spellings"
MARKS = "derived_fields"
# names the code that derives the hidden fields: a change of it moves every row to the new definition
DERIVED_BY = "v1"
UPGRADE_BATCH = 500
# a batch of large rows is written in parts, so that its derived fields never fill the memory
UPGRADE_WORDS = 100_000
DELETED_KEEP_MS = 86_400_000
# rows of one step over all words, so that no step runs into the time a read may take
WORDS_BATCH = 10_000
# the answer of MongoDB when the rows of a page are more than it holds for one document
FACET_TOO_LARGE = 4031700
NAMESPACE_EXISTS = 48
DISTINCT_TOO_LARGE = 17217
PAGE_ATTEMPTS = 3
# farther than any two points of the earth are apart
NO_POINT_M = 1e9
DELETED_SWEEP_MS = 3_600_000
# the facet counts of one request are independent reads: they run at once
_FACET_READS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="facet-read")

log = logging.getLogger("read_models")


def _older(key: dict, position: int) -> dict:
    return {**key, "$or": [{"_position": {"$exists": False}}, {"_position": {"$lt": position}}]}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class _Asked:
    def __init__(self, key) -> None:
        self.key, self.woken = key, threading.Event()
        self.leads = False
        self.found: dict = {}
        self.error: BaseException | None = None


class _Deletes:
    """The kept deletes of one read model. Every insert asks twice, so what the lanes ask while a read is
    under way goes out with the next one."""

    def __init__(self, name: str) -> None:
        self.name, self.lock = name, threading.Lock()
        self.waiting: list[_Asked] = []
        self.reading = False

    def position(self, key) -> int | None:
        """Where the row was removed, as stored after this call began."""
        asked = _Asked(key)
        with self.lock:
            self.waiting.append(asked)
            asked.leads, self.reading = not self.reading, True
        if not asked.leads:
            asked.woken.wait()
        if asked.leads:
            self._read()
        if asked.error is not None:
            raise asked.error
        return asked.found.get(key)

    def _read(self) -> None:
        with self.lock:
            batch, self.waiting = self.waiting, []
        found: dict = {}
        error: BaseException | None = None
        try:
            # a bare command: a cursor costs the driver as much as a write
            answer = get_db().command("find", self.name + "_deleted", filter={"_id": {"$in": [a.key for a in batch]}},
                                      batchSize=len(batch), singleBatch=True)
            found = {row["_id"]: row["position"] for row in answer["cursor"]["firstBatch"]}
        except BaseException as failure:
            error = failure
        with self.lock:
            following = self.waiting[0] if self.waiting else None
            self.reading = following is not None
        if following is not None:
            following.leads = True
            following.woken.set()
        for asked in batch:
            asked.found, asked.error = found, error
            asked.woken.set()


class _ByName(dict):
    def __missing__(self, name: str) -> _Deletes:
        return self.setdefault(name, _Deletes(name))


_DELETES = _ByName()


def _make(collection) -> None:
    try:
        get_db().create_collection(collection.name, check_exists=False)
    except OperationFailure as error:
        if error.code != NAMESPACE_EXISTS:
            raise


@dataclass(frozen=True)
class ReadModel:
    """One read model: its collection, the field that names a row, and what a row stores besides its fields."""

    name: str
    key: str
    indexes: tuple = ()
    copies: dict[str, str] = declared(default_factory=dict)  # a text field -> the hidden field with its sort copy
    sorts: tuple[str, ...] = ()  # every field a query sorts by
    search: dict | None = None
    removes: bool = False  # an event removes rows, so an insert asks for the deletes

    @property
    def rows(self):
        return get_db()[self.name]

    @property
    def deleted(self):
        """The deletes: the id of a removed row, the position of its delete and when that was handled."""
        return get_db()[self.name + "_deleted"]

    @property
    def vocabulary(self):
        """The words the rows hold: the search reads it instead of every row's words."""
        return get_db()[self.name + "_vocabulary"]

    @property
    def definition(self) -> str | None:
        """Names the derived fields of the rows; None for a read model without any."""
        if not self.copies and self.search is None:
            return None
        parts = [DERIVED_BY]
        if self.copies:
            parts.append("sort " + ",".join(self.copies))
        if self.search is not None:
            parts.append("words " + ",".join(name for name, _ in self.search["fields"]))
            parts += [name for name in ("second", "stemming") if self.search.get(name)]
            if self.search.get("branches"):
                parts.append("branches " + ",".join(self.search["branches"]))
        return " ".join(parts)

    def derived(self, row: dict) -> dict:
        """The hidden fields of a row: the sort copies of its texts and its search words."""
        hidden = {copy: sort_value(row.get(name)) for name, copy in self.copies.items()}
        if self.search is not None:
            indexed = reindex(row, self.search)
            hidden |= {name: indexed[name] for name in (WORDS, BRANCH, SPELLINGS)}
        return hidden

    # --- what the projection writes

    def insert(self, key, row: dict, position: int) -> None:
        """The whole row as of the event at `position`; a row that a later event removed stays removed."""
        whole = {self.key: key, **row}
        stored = {**whole, **self.derived(whole)}
        self._settled(key, lambda: self._insert({self.key: key}, stored, position))

    def _insert(self, key: dict, stored: dict, position: int) -> None:
        if self._removed_later(key, position):
            return
        # no moment without the row: it is replaced whole, or inserted when there is none
        with contextlib.suppress(DuplicateKeyError):  # the row is there, and at least as new
            self.rows.replace_one(_older(key, position), {**stored, "_position": position}, upsert=True)
        # again, since another worker may have removed it while it was written
        self._removed_later(key, position)

    def _removed_later(self, key: dict, position: int) -> bool:
        """Removed later than this event: a worker may have written the row after the delete and ended, so it goes here."""
        if not self.removes:
            return False
        removed = _DELETES[self.name].position(key[self.key])
        if removed is None or removed < position:
            return False
        self.rows.delete_one(_older(key, removed))
        return True

    def update(self, key, fields: dict, position: int) -> None:
        """Some fields of the row as of the event at `position`, with the hidden fields that follow them."""
        if self.search is not None and any(name in fields for name, _ in self.search["fields"]):
            while not self._update_words(key, fields, position):
                pass
            return
        copies = {copy: sort_value(fields[name]) for name, copy in self.copies.items() if name in fields}
        self.rows.update_one(_older({self.key: key}, position), {"$set": {**fields, **copies, "_position": position}})

    def _update_words(self, key, fields: dict, position: int) -> bool:
        """False when another worker wrote the row between the read and the write."""
        row = self.rows.find_one({self.key: key})
        if row is None or row.get("_position", -1) >= position:
            # this event may have landed in an attempt that failed before its words were settled
            self._settled(key, lambda: None)
            return True
        changed = {**fields, **self.derived({**row, **fields}), "_position": position}
        landed = []

        def write() -> None:
            as_read = {"_id": row["_id"], "_position": row.get("_position")}
            landed.append(self.rows.update_one(as_read, {"$set": changed}).matched_count)

        self._settled(key, write)
        return landed[-1] > 0

    def delete(self, key, position: int) -> None:
        """Removes the row, unless a newer event wrote it, and keeps the position of the delete."""
        def write() -> None:
            self.deleted.update_one({"_id": key}, {"$max": {"position": position}, "$set": {"at": _now()}}, upsert=True)
            self.rows.delete_one(_older({self.key: key}, position))

        self._settled(key, write)

    def _settled(self, key, write) -> None:
        """Runs a write of one row; the vocabulary of a searched read model follows the row."""
        if self.search is None:
            write()
            return

        def stored() -> dict | None:
            return self.rows.find_one({self.key: key}, {WORDS: 1})

        write_words(self.rows, self.vocabulary, _row_key({self.key: key}), stored(), write, stored)

    def forget_deletes(self, cursor: int | None) -> None:
        """Drops the deletes no redelivery can ask for any more: old ones, below the stored cursor."""
        if cursor is None or not self.removes:
            return
        before = dt.datetime.now(dt.timezone.utc) - dt.timedelta(milliseconds=DELETED_KEEP_MS)
        at = before.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        self.deleted.delete_many({"at": {"$lt": at}, "position": {"$lt": cursor}})

    # --- boot

    def ensure_indexes(self) -> None:
        """Both roles make every collection and index before they serve or write; no row is changed here."""
        # made by its first write, a collection holds up every other lane until the disk is done
        for collection, used in ((self.rows, True), (self.vocabulary, self.search is not None), (self.deleted, self.removes)):
            if used:
                _make(collection)
        for keys, options in self.indexes:
            self.rows.create_index(keys, **options)

    def upgraded(self) -> bool:
        """Every row has the derived fields of this release."""
        return self.definition is None or (get_db()[MARKS].find_one({"_id": self.name}) or {}).get("definition") == self.definition

    def upgrade(self) -> None:
        """Gives every row the derived fields of this release, before the projections write. It goes on
        where an upgrade before it stopped; two workers may do it at once. The mark is written last."""
        if self.definition is None:
            return
        if not self.upgraded():
            self._upgrade()
        if self.search is not None:
            reconcile_words(self.rows, self.vocabulary)
        get_db()[MARKS].update_one({"_id": self.name, "upgrading.definition": self.definition},
                                   {"$set": {"definition": self.definition}, "$unset": {"upgrading": ""}})

    def _upgrade(self) -> None:
        marks, this = get_db()[MARKS], {"_id": self.name}
        fresh = {"definition": self.definition, "after": None}
        marks.update_one(this, {"$setOnInsert": {"upgrading": fresh}}, upsert=True)
        marks.update_one({**this, "upgrading.definition": {"$ne": self.definition}}, {"$set": {"upgrading": fresh}})
        after = ((marks.find_one(this) or {}).get("upgrading") or {}).get("after")
        log.info('%s: upgrade of the rows to "%s" starts %s', self.name, self.definition,
                 "at the first row" if after is None else f"after {after}")
        seen = 0
        while True:
            count, last = self._upgrade_batch({} if after is None else {"_id": {"$gt": after}})
            seen += count
            if count < UPGRADE_BATCH:
                break
            after = last
            marks.update_one({**this, "upgrading.definition": self.definition}, {"$max": {"upgrading.after": after}})
            if seen % (20 * UPGRADE_BATCH) == 0:
                log.info("%s: %d rows looked at", self.name, seen)
        log.info("%s: every row follows its definition, %d rows looked at", self.name, seen)

    def _upgrade_batch(self, rest: dict) -> tuple[int, object]:
        """Upgrades the next UPGRADE_BATCH rows; answers how many there were and the `_id` of the last one."""
        count, last, words = 0, None, 0
        operations: list[UpdateOne] = []
        for row in self.rows.find(rest).sort("_id", ASCENDING).limit(UPGRADE_BATCH):
            count, last, hidden = count + 1, row["_id"], self.derived(row)
            if all(name in row and row[name] == value for name, value in hidden.items()):
                continue
            # a row that a projection wrote since the read has its derived fields already
            operations.append(UpdateOne({"_id": row["_id"], "_position": row.get("_position")}, {"$set": hidden}))
            words += len(hidden.get(WORDS) or ())
            if words >= UPGRADE_WORDS:
                self.rows.bulk_write(operations, ordered=False)
                operations, words = [], 0
        if operations:
            self.rows.bulk_write(operations, ordered=False)
        return count, last

    # --- what the queries read

    def reader(self) -> Rows:
        hidden = {"_id": 0, "_position": 0, WORDS: 0, BRANCH: 0, SPELLINGS: 0, **dict.fromkeys(self.copies.values(), 0)}
        return Rows(self, hidden)


class Rows:
    """The rows of one read model as the store of the query runtime (`run_store`)."""

    def __init__(self, model: ReadModel, projection: dict) -> None:
        self.collection = model.rows
        self.words = model.vocabulary
        self.projection = projection
        self.branches = bool(model.search and model.search.get("branches"))
        # field -> the stored fields it sorts by (a text: sort copy, then text)
        self.order = {name: (model.copies[name], name) if name in model.copies else (name,) for name in model.sorts}
        self.key = model.key

    def page(self, filters, order, offset: int, limit: int) -> tuple[list[dict], int] | None:
        """One page in the runtime's order, cut and counted by Mongo (strings compare by their
        bytes, a missing value first ascending and last descending, as the runtime puts them)."""
        sort: dict[str, int] = {}
        for field, descending, kind in order:
            attrs = self.order.get(field)
            if not attrs or (kind == "text") != (len(attrs) == 2):
                return None
            sort.update((attr, -1 if descending else 1) for attr in attrs)
        sort.setdefault(self.key, 1)  # the key as it is breaks every tie
        admitted = {"$match": self._query(None, filters)}
        cut: list[dict] = [{"$sort": sort}, {"$skip": _int64(offset)}, {"$limit": _int64(limit)}]
        read = self._counted(admitted, [*cut, {"$project": self.projection}])
        return self._large_page(admitted, cut) if read is None else read

    def _counted(self, admitted: dict, cut: list[dict]) -> tuple[list[dict], int] | None:
        """One read for the page and the count: a row landing between two reads would sit in only one. Each
        row is a document of the cursor, since one document holds 16 MB only. None when the store cannot
        hold the page at once."""
        try:
            found = list(self.collection.aggregate([
                admitted, {"$facet": {"rows": cut, "total": [{"$count": "n"}]}},
                {"$unwind": {"path": "$rows", "preserveNullAndEmptyArrays": True}}]))
        except OperationFailure as error:
            if error.code == FACET_TOO_LARGE:
                return None
            raise
        return [row["rows"] for row in found if "rows" in row], found[0]["total"][0]["n"] if found[0]["total"] else 0

    def _large_page(self, admitted: dict, cut: list[dict]) -> tuple[list[dict], int]:
        """First which rows and how many, then exactly these versions of them; one that changed in between
        makes the page old, so it is read again."""
        shown = {name: 0 for name in self.projection if name != "_id"}
        for attempt in range(PAGE_ATTEMPTS):
            keys, total = self._counted(admitted, [*cut, {"$project": {"_position": 1}}]) or ([], 0)
            if not keys:
                return [], total
            versions = {"$or": [{"_id": row["_id"], "_position": row.get("_position")} for row in keys]}
            found = {row.pop("_id"): row for row in self.collection.find(versions, shown)}
            if len(found) == len(keys) or attempt == PAGE_ATTEMPTS - 1:
                break
        return [found[row["_id"]] for row in keys if row["_id"] in found], total

    def distinct(self, field: str) -> set[str]:
        # an index scan answers null for a row not indexed yet
        return {w for w in self.collection.distinct(field) if isinstance(w, str)}

    def vocabulary(self) -> tuple[frozenset[str], frozenset[str]]:
        """Every stored word (the vocabulary collection's copy) and every stored branch word. The same
        object comes back while neither changed, so the runtime cuts a repeated query once."""
        branch = _FACET_READS.submit(self.distinct, BRANCH) if self.branches else None
        words = vocabulary_words(self.words)
        branch_words = frozenset(branch.result()) if branch is not None else frozenset()
        with _VOCABULARY_LOCK:
            held = _CORPORA.get(self.collection.full_name)
            if held is not None and held[0] is words and held[1] == branch_words:
                return held
            corpus = _CORPORA[self.collection.full_name] = (words, branch_words)
            return corpus

    def find(self, words: list[list[str]] | None, filters: list[tuple[str, str, object]]) -> list[dict]:
        return list(self.collection.find(self._query(words, filters), self.projection))

    def candidates(self, words: list[list[str]], filters, fields) -> list[Candidate]:
        """The rows storing a word of each group, slim, each with the words of `words` it stores
        per search field: Mongo drops the other words before they leave the store."""
        wanted = sorted({w for group in words for w in group})
        projection: dict = {"_id": 0, **{field: 1 for field in fields}}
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

    def nearest(self, filters, geo: tuple[str, str], point: tuple[float, float], offset: int, limit: int, fields):
        """These fields of every row within NEAR_MARGIN_M of the (offset + limit)-th nearest by Mongo's distance, and the
        count of rows the filters admit. A row without a point stands behind all others."""
        lat, lng = geo
        whole = {"documents": ["unbounded", "unbounded"]}
        # every row learns the count and the (offset + limit)-th distance (the least shifted one,
        # whatever order ties take), so one read answers both; past the end one row brings the count
        near = {"$or": [{"$eq": ["$_reach", None]}, {"$lte": ["$_distance", {"$add": ["$_reach", NEAR_MARGIN_M]}]}]}
        found = list(self.collection.aggregate([
            {"$match": self._query(None, filters)},
            # the window holds only what the order needs, so it stays small
            {"$project": {"_id": 0, **dict.fromkeys(fields, 1)}},
            {"$addFields": {"_distance": _distance("$" + lat, "$" + lng, point)}},
            {"$setWindowFields": {"sortBy": {"_distance": 1}, "output": {
                "_count": {"$count": {}, "window": whole},
                "_place": {"$documentNumber": {}},
                "_reach": {"$shift": {"output": "$_distance", "by": min(offset + limit - 1, 2**31 - 1)}},  # Mongo shifts by an int32 at most
            }}},
            {"$setWindowFields": {"sortBy": {"_distance": 1}, "output": {"_reach": {"$min": "$_reach", "window": whole}}}},
            {"$match": {"$expr": {"$cond": [{"$gt": ["$_count", _int64(offset)]}, near, {"$eq": ["$_place", 1]}]}}},
            {"$project": {"_id": 0, "_count": 1, **dict.fromkeys(fields, 1)}},
        ]))
        total = found[0]["_count"] if found else 0
        for row in found:
            del row["_count"]
        return found if offset < total else [], total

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


def _distance(lat, lng, point: tuple[float, float]) -> dict:
    """The runtime's haversine as a Mongo expression; NEAR_MARGIN_M covers its last bits. NO_POINT_M without a point."""
    p1, p2 = {"$degreesToRadians": float(point[0])}, {"$degreesToRadians": lat}
    half_dp = {"$divide": [{"$subtract": [p2, p1]}, 2]}
    half_dl = {"$divide": [{"$degreesToRadians": {"$subtract": [lng, float(point[1])]}}, 2]}
    a = {"$add": [
        {"$pow": [{"$sin": half_dp}, 2]},
        {"$multiply": [{"$cos": p1}, {"$cos": p2}, {"$pow": [{"$sin": half_dl}, 2]}]},
    ]}
    away = {"$multiply": [2 * EARTH_RADIUS_M, {"$asin": {"$sqrt": {"$min": [1.0, a]}}}]}
    return {"$cond": [{"$or": [{"$lte": [lat, None]}, {"$lte": [lng, None]}]}, NO_POINT_M, away]}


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
        vocabulary.update_one({"_id": VERSION_ID}, {"$inc": {"version": 1}, "$unset": {"unannounced": ""}}, upsert=True)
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
        # a worker that dies before it announces leaves the mark for the next boot
        unannounced = UpdateOne({"_id": VERSION_ID}, {"$set": {"unannounced": True}}, upsert=True)
        added = vocabulary.bulk_write([*(UpdateOne({"_id": w}, {"$unset": {"leaving": ""}}, upsert=True) for w in words),
                                       unannounced], ordered=False).upserted_count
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


def every_word(rows) -> set[str]:
    """The words of all rows: from their index, or in steps when one answer cannot hold them."""
    try:
        return {word for word in rows.distinct(WORDS) if isinstance(word, str)}
    except OperationFailure as error:
        if error.code != DISTINCT_TOO_LARGE:
            raise
    words: set[str] = set()
    after: dict = {}
    while True:
        last = next(rows.find(after, {"_id": 1}).sort("_id", ASCENDING).skip(WORDS_BATCH - 1).limit(1), None)
        step = after if last is None else {"_id": {**after.get("_id", {}), "$lte": last["_id"]}}
        read = rows.aggregate([{"$match": step}, {"$project": {"w": "$" + WORDS}}, {"$unwind": "$w"}, {"$group": {"_id": "$w"}}])
        words.update(row["_id"] for row in read if isinstance(row["_id"], str))
        if last is None:
            return words
        after = {"_id": {"$gt": last["_id"]}}


def reconcile_words(rows, vocabulary) -> None:
    """Makes the vocabulary equal to the words the rows hold; run at start, before the projections write."""
    held = every_word(rows)
    known = [str(d["_id"]) for d in vocabulary.find(WORD_DOCS, {"_id": 1})]
    kept = set(known)
    missing = sorted(held - kept)
    for i in range(0, len(missing), 1000):
        _add_words(vocabulary, missing[i:i + 1000])
    stale = [w for w in known if w not in held]
    for i in range(0, len(stale), 16):
        _drop_words(rows, vocabulary, stale[i:i + 16])
    if (vocabulary.find_one({"_id": VERSION_ID}) or {}).get("unannounced"):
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
