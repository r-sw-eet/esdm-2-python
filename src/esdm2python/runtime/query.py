"""Query parameters (proposal 0008) and the search index (proposal 0009), store-neutral.

The generated finder loads the read model's rows and hands them to `run` together with the
request's query string and the query's spec (emitted per query). Everything that decides an
answer - parsing, constraints, the German phone-book sort copy, words, relevance, facets and
distance - lives here, so both targets of this generator answer byte for byte alike.
"""

from __future__ import annotations

import functools
import math
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor

from .values import in_utc, is_day

# a read model's texts come back on every query: their words and sort copies are folded once
FOLDED_LIMIT = 50_000
# a factor depends only on the query word and the stored word, and both kinds of words recur
FACTOR_LIMIT = 200_000
DEFAULT_PAGE_SIZE = 50
DEFAULT_MAX_PAGE_SIZE = 200
EARTH_RADIUS_M = 6371000
_NO_SPELLINGS: tuple[set[str], set[str]] = (set(), set())  # shared, never changed

MAX_WHOLE = 2**53 - 1
_PAGE_DIGITS = 18  # a longer page number is beyond the last page just the same
_INTEGER = re.compile(r"-?(0|[1-9][0-9]*)")
_NUMBER = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?")
_FIRST = {"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}
_SECOND = {"ä": "a", "ö": "o", "ü": "u", "ß": "ss"}
_FIRST_SPELLING, _SECOND_SPELLING = str.maketrans(_FIRST), str.maketrans(_SECOND)
_ASCII_WORD = re.compile(r"[A-Za-z0-9]+")  # for ASCII text exactly the letters and decimal digits
_STEM_SUFFIXES = ("ern", "en", "er", "em", "es", "e", "s", "n")
_VERB_PREFIXES = ("be", "ge", "ver", "zer", "ent", "er", "miss")
_MISSING = object()
# the independent reads of one request (a page beside its facet counts) run at once
_READS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="query-read")


def _memo(limit: int):
    """Remember a function's answers, at most `limit` of them: a full memo is cleared whole, so a
    working set that fits stays and one that does not never grows the process."""

    def wrap(fn):
        table: dict = {}

        @functools.wraps(fn)
        def remembered(*args):
            found = table.get(args, _MISSING)
            if found is _MISSING:
                if len(table) >= limit:
                    table.clear()
                found = table[args] = fn(*args)
            return found

        remembered.memo = table
        return remembered

    return wrap


class Candidate(dict):
    """A slim search candidate: the row fields an answer reads, and as `words` per search field
    the (first, second) spellings the row stores among the words a query word can match."""

    __slots__ = ("words",)

    def __init__(self, row: dict, words: dict[str, tuple[set[str], set[str]]]) -> None:
        super().__init__(row)
        self.words = words


class QueryRefusal(Exception):
    """A request that does not fit the query's parameters: 400 in 1003's error shape."""

    def __init__(self, parameter: str, message: str, code: str = "INVALID_PARAMETER") -> None:
        super().__init__(message)
        self.parameter = parameter
        self.message = message
        self.code = code
        self.query = ""

    def body(self) -> dict:
        return {
            "error": "INVALID_INPUT",
            "message": self.message,
            "details": {"errorCode": self.code, "query": self.query, "parameter": self.parameter},
        }


# --- words and the sort copy (0008 §4, 0009 §2) -------------------------------------------


def _strip_marks(text: str) -> str:
    if text.isascii():  # no combining marks to strip; a fold runs this per word of every row
        return text
    return "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")


def _cut(text: str) -> list[str]:
    if text.isascii():
        return _ASCII_WORD.findall(text)
    words, current = [], []
    for c in text:
        category = unicodedata.category(c)
        if category.startswith("L") or category == "Nd":
            current.append(c)
        elif current:
            words.append("".join(current))
            current = []
    if current:
        words.append("".join(current))
    return words


def _spell(text: str, table: dict[int, str]) -> str:
    return text.translate(table)


def words(text: str) -> list[str]:
    """Steps 1 to 4 of the sort copy: the words of a text, in their first spelling."""
    return list(_words(text))


@_memo(FOLDED_LIMIT)
def _words(text: str) -> tuple[str, ...]:
    lowered = unicodedata.normalize("NFC", text).lower()
    return tuple(_cut(_strip_marks(_spell(lowered, _FIRST_SPELLING))))


def words_with_second(text: str) -> list[tuple[str, str | None]]:
    """Each word with its second spelling (`ä` as `a`), or None when it has none."""
    return list(_words_with_second(text))


@_memo(FOLDED_LIMIT)
def _words_with_second(text: str) -> tuple[tuple[str, str | None], ...]:
    lowered = unicodedata.normalize("NFC", text).lower()
    first = _cut(_strip_marks(_spell(lowered, _FIRST_SPELLING)))
    second = _cut(_strip_marks(_spell(lowered, _SECOND_SPELLING)))
    if len(first) != len(second):  # cannot happen: both spellings cut at the same characters
        return tuple((w, None) for w in first)
    return tuple((f, s if s != f else None) for f, s in zip(first, second))


def _digits(word: str) -> str:
    out: list[str] = []
    run: list[str] = []

    def flush() -> None:
        if not run:
            return
        value = "".join(run).lstrip("0") or "0"
        for i in range(0, len(value), 99):
            piece = value[i:i + 99]
            out.append(f"{len(piece):02d}{piece}")
        run.clear()

    for c in word:
        if unicodedata.category(c) == "Nd":
            run.append(c)
        else:
            flush()
            out.append(c)
    flush()
    return "".join(out)


@_memo(FOLDED_LIMIT)
def sort_copy(text: str) -> str:
    return " ".join(_digits(w) for w in _words(text))


def sort_value(value):
    """The sort copy a store keeps of a text it sorts by, as `_component` compares it."""
    return None if value is None else sort_copy(str(value))


def stem(word: str) -> str:
    """The light stemmer of 0009 §1: the longest suffix that fits is cut when at least 5 characters remain."""
    for suffix in _STEM_SUFFIXES:
        if word.endswith(suffix):
            rest = word[: -len(suffix)]
            if suffix.startswith("e") and rest[-1:] in ("a", "o", "u"):
                continue  # ue, ae and oe keep their second letter, so a shorter suffix may fit
            return rest if len(rest) >= 5 else word
    return word


def osa_distance(a: str, b: str, limit: int) -> int:
    """Optimal string alignment distance, cut off above `limit`."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    previous2: list[int] = []
    previous = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        current = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            current[j] = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                current[j] = min(current[j], previous2[j - 2] + 1)
        if min(current) > limit:
            return limit + 1
        previous2, previous = previous, current
    return previous[len(b)]


# the verdict depends only on the two words, and both recur on every search: rows share their
# words, and visitors repeat their queries
@_memo(FACTOR_LIMIT)
def _typo(word: str, stored: str, allowed: int) -> bool:
    return osa_distance(word, stored, allowed) <= allowed


def distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    d = 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, a)))
    return int(math.floor(d + 0.5))


# --- parameters (0008 §3, §5) --------------------------------------------------------------


def _declared(spec: dict) -> dict:
    params = dict(spec.get("params") or {})
    if spec.get("list"):
        params.setdefault("page", {"type": "integer", "minimum": 1, "default": 1})
        params.setdefault(
            "pageSize",
            {"type": "integer", "minimum": 1, "maximum": DEFAULT_MAX_PAGE_SIZE, "default": DEFAULT_PAGE_SIZE},
        )
    return params


def _number(name: str, raw: str) -> float:
    value = float(raw) if _NUMBER.fullmatch(raw) else math.inf
    if not math.isfinite(value):
        raise QueryRefusal(name, f'{name} must be a number')
    return value + 0.0  # -0 reads as 0


def _convert(name: str, raw: str, schema: dict):
    kind = schema.get("type", "string")
    if kind == "integer":
        # Only a page has no upper limit: one beyond the last is empty (0008 section 5).
        if not _INTEGER.fullmatch(raw) or (name != "page" and len(raw) > 17) or (
                name != "page" and abs(int(raw)) > MAX_WHOLE):
            raise QueryRefusal(name, f'{name} must be an integer')
        return int(raw[:_PAGE_DIGITS])
    if kind == "number":
        return _number(name, raw)
    if kind == "boolean":
        if raw not in ("true", "false"):
            raise QueryRefusal(name, f'{name} must be true or false')
        return raw == "true"
    if "\x00" in raw:
        raise QueryRefusal(name, f'{name} must not contain a NUL character')
    if schema.get("format") == "date-time":
        moment = in_utc(raw)
        if moment is None:
            raise QueryRefusal(name, f'{name} must be a date-time with a time zone')
        return moment
    if schema.get("format") == "date" and not is_day(raw):
        raise QueryRefusal(name, f'{name} must be an existing day')
    return unicodedata.normalize("NFC", raw)


def _default(schema: dict):
    """As a request would give it: a date-time in UTC."""
    value, items = schema["default"], schema.get("items") or {}
    if isinstance(value, list):
        return [_default({**items, "default": item}) for item in value]
    return in_utc(value) or value if schema.get("format") == "date-time" and isinstance(value, str) else value


def _check(name: str, value, schema: dict) -> None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise QueryRefusal(name, f'{name} must be at least {schema["minimum"]}')
        if "maximum" in schema and value > schema["maximum"]:
            raise QueryRefusal(name, f'{name} must be at most {schema["maximum"]}')
    if isinstance(value, str) and "maxLength" in schema and len(value) > schema["maxLength"]:
        raise QueryRefusal(name, f'{name} must be at most {schema["maxLength"]} characters')
    if "enum" in schema and value not in schema["enum"]:
        allowed = " | ".join(str(v) for v in schema["enum"])
        raise QueryRefusal(name, f'{name} must be one of: {allowed}')


def parse_params(spec: dict, query: dict[str, list[str]]) -> dict:
    """The request's parameters, typed and checked; raises QueryRefusal on anything that does not fit."""
    try:
        return _parse_params(spec, query)
    except QueryRefusal as refusal:
        refusal.query = spec["name"]
        raise


def _parse_params(spec: dict, query: dict[str, list[str]]) -> dict:
    params = _declared(spec)
    values: dict = {}
    for name in sorted(query):
        if name not in params:
            raise QueryRefusal(name, f'{name} is not a parameter of {spec["name"]}', "UNKNOWN_PARAMETER")
    for name, schema in params.items():
        if name not in query:
            if "default" in schema:
                values[name] = _default(schema)
            continue
        raw = query[name]
        if schema.get("type") == "array":
            items = schema.get("items") or {}
            converted = [_convert(name, r, items) for r in raw]
            for item in converted:
                _check(name, item, items)
            values[name] = converted
            continue
        if len(raw) != 1:
            raise QueryRefusal(name, f'{name} takes one value')
        value = _convert(name, raw[0], schema)
        _check(name, value, schema)
        values[name] = value
    for name in spec.get("required") or []:
        if name not in values:
            raise QueryRefusal(name, f'{name} is required')
    if "near" in values and spec.get("geo"):
        values["near"] = _point(values["near"])
    sort = values.get("sort")
    if isinstance(sort, str) and "distance" in sort.split(",") and "near" not in values:
        raise QueryRefusal("near", 'sort by distance needs near')
    return values


def _point(raw: str) -> tuple[float, float]:
    parts = raw.split(",")
    if len(parts) != 2 or not all(_NUMBER.fullmatch(p.strip()) for p in parts):
        raise QueryRefusal("near", 'near must be a point <lat>,<lng>')
    lat, lng = float(parts[0]), float(parts[1])
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise QueryRefusal("near", 'near must lie within latitude -90 to 90 and longitude -180 to 180')
    return lat, lng


# --- the search (0009 §3, §4) --------------------------------------------------------------


class _Search:
    def __init__(self, config: dict, rows: list[dict], corpus: tuple[set[str], set[str]] | None = None) -> None:
        self.key = config.get("key", "id")
        self.fields: list[tuple[str, float]] = [(f, float(w)) for f, w in config["fields"]]
        self.prefix = config.get("prefix")
        self.typos = config.get("typos")
        self.second = config.get("second", True)
        self.stemming = config.get("stemming", False)
        self.branches = config.get("branches")
        self.synonyms: dict[str, set[str]] = {}
        for word, partners in (config.get("synonyms") or {}).items():
            for partner in partners:
                self.synonyms.setdefault(self._norm(word), set()).add(self._norm(partner))
                self.synonyms.setdefault(self._norm(partner), set()).add(self._norm(word))
        self.index = {self._key(r): self._row_words(r) for r in rows}
        self.vocabulary: set[str] = set()
        self.branch_words: set[str] = set()
        if corpus is not None:  # the store's words of every row, while `rows` are only candidates
            self.vocabulary, self.branch_words = set(corpus[0]), set(corpus[1])
            return
        for fields in self.index.values():
            words_of, branch_of = self._stored(fields)
            self.vocabulary |= words_of
            self.branch_words |= branch_of

    def _stored(self, fields: dict[str, tuple[set[str], set[str]]]) -> tuple[set[str], set[str]]:
        words_of: set[str] = set()
        branch_of: set[str] = set()
        for name, (first, second) in fields.items():
            words_of |= first | second
            if self.branches and name in self.branches:
                branch_of |= first
        return words_of, branch_of

    def stored_words(self, row: dict) -> tuple[list[str], list[str]]:
        """What a store keeps per row to narrow a search: every word, and the branch words."""
        words_of, branch_of = self._stored(self._row_words(row))
        return sorted(words_of), sorted(branch_of)

    def field_words(self, row: dict) -> tuple[dict[str, tuple[list[str], list[str]]], list[str]]:
        """Per search field its first and second spellings, and the branch words."""
        fields = self._row_words(row)
        return {name: (sorted(first), sorted(second)) for name, (first, second) in fields.items()}, sorted(self._stored(fields)[1])

    def _key(self, row: dict) -> str:
        return str(row.get(self.key))

    def _norm(self, word: str) -> str:
        folded = words(word)
        base = folded[0] if folded else ""
        return stem(base) if self.stemming else base

    def _row_words(self, row: dict) -> dict[str, tuple[set[str], set[str]]]:
        if isinstance(row, Candidate):  # the store's words stand in for the text it left out
            return {name: row.words.get(name, _NO_SPELLINGS) for name, _ in self.fields}
        out = {}
        for name, _ in self.fields:
            value = row.get(name)
            texts = value if isinstance(value, list) else [value]
            first: set[str] = set()
            second: set[str] = set()
            for text in texts:
                if not isinstance(text, str):
                    continue
                for word, alternative in words_with_second(text):
                    first.add(stem(word) if self.stemming else word)
                    if alternative is not None and self.second:
                        second.add(stem(alternative) if self.stemming else alternative)
            out[name] = (first, second)
        return out

    def query_words(self, q: str) -> list[tuple[str, float]]:
        """Each query word once, with the factor a prefix cut halves it to (0009 §1)."""
        seen: list[str] = []
        for word in words(q):
            token = stem(word) if self.stemming else word
            if token not in seen:
                seen.append(token)
        out = []
        for token in seen:
            factor = 1.0
            if self.branches and token not in self.vocabulary:
                for prefix in _VERB_PREFIXES:
                    rest = token[len(prefix):]
                    if token.startswith(prefix) and rest and rest in self.branch_words:
                        token, factor = rest, 0.5
                        break
            out.append((token, factor))
        return out

    def _best(self, word: str, first: set[str], second: set[str]) -> float:
        best = 0.0
        exact = {word} | self.synonyms.get(word, set())
        if exact & first:
            return 1.0
        if exact & second:
            best = 0.5
        if self.prefix is not None and len(word) >= self.prefix:
            if any(w.startswith(word) for w in first):
                best = max(best, 0.5)
            elif any(w.startswith(word) for w in second):
                best = max(best, 0.25)
        if self.typos is not None and best < 0.25:
            low, high = self.typos
            allowed = 2 if len(word) >= high else 1 if len(word) >= low else 0
            if allowed:
                if any(_typo(word, w, allowed) for w in first):
                    best = max(best, 0.25)
                elif any(_typo(word, w, allowed) for w in second):
                    best = max(best, 0.125)
        return best

    def candidates(self, word: str) -> list[str]:
        """The vocabulary words `_best` gives points for: a row matches the query word exactly
        when it stores one of them, in any field and either spelling."""
        exact = {word} | self.synonyms.get(word, set())
        prefix = self.prefix is not None and len(word) >= self.prefix
        allowed = 0
        if self.typos is not None:
            low, high = self.typos
            allowed = 2 if len(word) >= high else 1 if len(word) >= low else 0
        return sorted(
            w for w in self.vocabulary
            if w in exact or (prefix and w.startswith(word)) or (allowed and _typo(word, w, allowed))
        )

    def match(self, row: dict, query: list[tuple[str, float]]) -> tuple[float, list[str]] | None:
        fields = self.index.get(self._key(row)) or self._row_words(row)
        score, hit_fields = 0.0, set()
        for word, factor in query:
            best = 0.0
            for name, weight in self.fields:
                first, second = fields[name]
                found = self._best(word, first, second)
                if found:
                    hit_fields.add(name)
                    best = max(best, weight * found * factor)
            if not best:
                return None
            score += best
        return score, [name for name, _ in self.fields if name in hit_fields]


# --- ordering (0008 §4) --------------------------------------------------------------------


def _component(kind: str, value):
    if value is None:
        return (0,)
    if kind == "text":
        return (1, sort_copy(str(value)).encode(), str(value).encode())
    if kind == "bytes":
        return (1, str(value).encode())
    return (1, value)


def _order(spec: dict, sort: str | None, scored: list[tuple[dict, float, int | None, list[str]]]):
    kinds = spec.get("fields") or {}
    key = spec.get("key", "id")
    parts = [p for p in (sort or "").split(",") if p]

    def components(entry):
        row, score, distance, _ = entry
        out = []
        for part in parts:
            descending = part.startswith("-")
            name = part.lstrip("-")
            if name == "relevance":
                out.append((-score, False))
            elif name == "distance":
                out.append((distance if distance is not None else math.inf, False))
            else:
                out.append((_component(kinds.get(name, "text"), row.get(name)), descending))
        own = row.get(key)
        out.append(((1, own.encode()) if isinstance(own, str) else _component("number", own), False))
        return out

    # each row's sort copy once, then one stable pass per component from the last to the first
    decorated = [(components(entry), entry) for entry in scored]
    for position in reversed(range(len(parts) + 1)):
        descending = position < len(parts) and parts[position].startswith("-")
        decorated.sort(key=lambda item: item[0][position][0], reverse=descending)
    return [entry for _, entry in decorated]


def _away(row: dict, geo, near: tuple[float, float] | None) -> int | None:
    """The distance of a row from `near`; None without a point to measure from or of its own."""
    if near is None:
        return None
    lat, lng = row.get(geo[0]), row.get(geo[1])
    if lat is None or lng is None:
        return None
    return distance_m(near[0], near[1], float(lat), float(lng))


def _hit(matched: list[str], distance: int | None) -> dict:
    return {"matchedIn": matched} if distance is None else {"matchedIn": matched, "distance": distance}


# --- the answer (0008 §5, 0009 §5 and §7) --------------------------------------------------


def _applies(constraint: dict, values: dict) -> bool:
    return all(name in values for name in constraint["params"])


def _passes(row: dict, constraints: list[dict], values: dict) -> bool:
    for constraint in constraints:
        try:
            if constraint["test"](row, values) is not True:
                return False
        except (TypeError, ValueError, AttributeError):
            return False
    return True


def _facet_counts(rows: list[dict], field: str) -> list[dict]:
    counts: dict[str, int] = {}
    for row in rows:
        value = row.get(field)
        for item in set(value) if isinstance(value, list) else [value]:
            if isinstance(item, str):
                counts[item] = counts.get(item, 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].encode()))
    return [{"value": value, "count": count} for value, count in ordered]


def _searcher(spec: dict, rows: list[dict], corpus=None) -> _Search:
    return _Search({**spec["search"], "key": spec.get("key", "id")}, rows, corpus)


def answer(spec: dict, rows: list[dict], values: dict, corpus: tuple[set[str], set[str]] | None = None) -> dict:
    applied = [c for c in spec.get("constraints") or [] if _applies(c, values)]
    q = values.get("q") if spec.get("search") else None
    # without a query text no row is matched, so no row's words are needed
    search = _searcher(spec, rows, corpus) if isinstance(q, str) and q.strip() else None
    query_words = search.query_words(q) if search and isinstance(q, str) and q.strip() else []
    facets = spec.get("facets") or []

    if search and not query_words:
        out: dict = {"items": [], "total": 0}
        if facets:
            out["facets"] = {f: [] for f in facets}
        if spec.get("geo") and "near" in values:
            out["hits"] = []
        return out

    word_hits: dict[int, tuple[float, list[str]]] = {}
    word_rows = []
    for index, row in enumerate(rows):
        if search:
            found = search.match(row, query_words)
            if found is None:
                continue
            word_hits[index] = found
        word_rows.append((index, row))

    lookup = spec.get("lookup")
    if lookup and lookup in values:
        key = spec.get("key", "id")
        word_rows = [(i, r) for i, r in word_rows if r.get(key) == values[lookup]]
    matched = [(i, r) for i, r in word_rows if _passes(r, applied, values)]
    near = values.get("near") if spec.get("geo") else None
    scored = []
    for index, row in matched:
        score, fields = word_hits.get(index, (0.0, []))
        scored.append((row, score, _away(row, spec.get("geo"), near), fields))

    ordered = _order(spec, values.get("sort"), scored)
    total = len(ordered)
    if spec.get("list"):
        start = (values["page"] - 1) * values["pageSize"]
        page = ordered[start:start + values["pageSize"]]
    else:
        page = _order(spec, None, scored)[:1]

    out = {"items": [row for row, _, _, _ in page], "total": total}
    if facets:
        out["facets"] = {}
        for field in facets:
            others = [c for c in applied if field not in c["fields"]]
            out["facets"][field] = _facet_counts([r for _, r in word_rows if _passes(r, others, values)], field)
    if query_words or near is not None:
        out["hits"] = [_hit(fields, distance) for _, _, distance, fields in page]
    return out


def answered(finder, query: dict[str, list[str]]) -> dict:
    """A finder's answer inside the routed query: a refusal is raised there, so it is a failed route."""
    status, body = finder(query)
    if status != 200:
        details = body["details"]
        refusal = QueryRefusal(details["parameter"], body["message"], details["errorCode"])
        refusal.query = details["query"]
        raise refusal
    return body


def run(spec: dict, rows: list[dict], query: dict[str, list[str]]) -> tuple[int, dict]:
    """The status and body of one request: 200 with the answer, or 400 with the refusal."""
    try:
        values = parse_params(spec, query)
    except QueryRefusal as refusal:
        return 400, refusal.body()
    return 200, answer(spec, rows, values)


# --- narrowing inside the store ------------------------------------------------------------


def stored_words(search: dict, row: dict) -> tuple[list[str], list[str]]:
    """The words a store indexes for one row of a searched read model."""
    return _Search(search, []).stored_words(row)


def field_words(search: dict, row: dict) -> tuple[dict[str, tuple[list[str], list[str]]], list[str]]:
    """The words a store keeps per search field of one row (first, second spellings), and its
    branch words; a `Candidate` brings the ones a query word can match back."""
    return _Search(search, []).field_words(row)


def reindex(row: dict, search: dict) -> dict:
    """The row with the words a store keeps for search: `_words` (every spelling), `_branch`
    (branch words) and `_spellings` (each word with its field and spelling)."""
    fields, branch = field_words(search, row)
    found = sorted({w for first, second in fields.values() for w in (*first, *second)})
    spellings = [{"f": f, "w": w, "s": second} for f, pair in fields.items() for second in (False, True) for w in pair[second]]
    return {**row, "_words": found, "_branch": branch, "_spellings": spellings}


def narrowing(spec: dict, values: dict) -> list[tuple[str, str, object]]:
    """Store filters that admit at least every row the answer can use: the key lookup, and the
    plain equality constraints on fields no facet counts. The runtime re-checks every row."""
    out: list[tuple[str, str, object]] = []
    lookup = spec.get("lookup")
    if lookup and lookup in values and spec.get("lookup_store"):
        out.append(("eq", spec.get("key", "id"), values[lookup]))
    facets = set(spec.get("facets") or [])
    for constraint in spec.get("constraints") or []:
        store = constraint.get("store")
        if store and _applies(constraint, values) and store[1] not in facets:
            op, field, param = store
            out.append((op, field, values[param]))
    return out


def run_store(spec: dict, store, query: dict[str, list[str]]) -> tuple[int, dict]:
    """`run`, but the store hands over only the rows that can match: those storing a matching
    word for every query word, narrowed further by `narrowing`. The answer stays the same.

    `store.vocabulary()` -> (every stored word, every stored branch word);
    `store.find(words, filters)` -> rows storing a word of each group in `words` (None: no
    word filter) that pass every `(op, field, value)` filter: `eq` (field = value), `in`
    (field in values), `has` (the array field holds value), `any` (it holds one of values).
    Optional `store.page(filters, order, offset, limit)` -> (rows, total) sorted as `_order`
    sorts, `order` as [(field, descending, kind)]; None when it cannot sort that order.
    Optional `store.facets({field: filters})` -> {field: {value: rows holding it}}, each row
    counted once and only string values; None when it cannot count one of them.
    Optional `store.nearest(filters, (lat, lng), point, offset, limit, fields)` -> (rows, total): these
    fields of every row whose store distance lies within NEAR_MARGIN_M of the (offset + limit)-th nearest, a row
    without a point behind all others, no row when offset passes the total.
    A store with `slim = True` takes `fields=` in `find`, so a list that reads every row
    (facets, a distance) loads only the fields the answer reads, then the page's full rows.
    Optional `store.candidates(words, filters, fields)` -> what `find(words, filters, fields)` reads,
    each row as a `Candidate`: per search field the sets of (first, second) spellings it stores
    among the words of `words`, so no row's text is cut into words again."""
    try:
        values = parse_params(spec, query)
    except QueryRefusal as refusal:
        return 400, refusal.body()
    q = values.get("q") if spec.get("search") else None
    groups = None
    corpus = None
    if isinstance(q, str) and q.strip():
        corpus = store.vocabulary()
        groups = _groups(spec, corpus, q)
        if not groups or not all(groups):
            return 200, answer(spec, [], values, corpus)
    if groups is None and hasattr(store, "page"):
        paged = _store_answer(spec, store, values)
        if paged is not None:
            return 200, paged
    if groups is None and getattr(store, "slim", False):
        return 200, _slim_answer(spec, store, values)
    if groups is not None and hasattr(store, "candidates"):
        return 200, _matched_answer(spec, store, values, groups, corpus)
    return 200, answer(spec, store.find(groups, narrowing(spec, values)), values, corpus)


# spec -> (the vocabulary last cut against, its groups per query text); a store that keeps its
# vocabulary hands out the same object until a write, so a repeated query is cut once
_GROUPS: dict[int, tuple[tuple, dict[str, list[list[str]]]]] = {}


def _groups(spec: dict, corpus: tuple[set[str], set[str]], q: str) -> list[list[str]]:
    held = _GROUPS.get(id(spec))
    if held is None or held[0] is not corpus or len(held[1]) >= 4096:
        held = _GROUPS[id(spec)] = (corpus, {})
    groups = held[1].get(q)
    if groups is None:
        search = _searcher(spec, [], corpus)
        groups = held[1][q] = [search.candidates(token) for token, _ in search.query_words(q)]
    return groups


def _matched_answer(spec: dict, store, values: dict, groups: list[list[str]], corpus) -> dict:
    """A search answered over slim candidates that bring their matchable words along; only the
    page's rows are read whole."""
    out = answer(spec, store.candidates(groups, narrowing(spec, values), _fields_read(spec, values)), values, corpus)
    return _whole_page(spec, store, out, values, corpus)


def _still_hit(spec: dict, values: dict, corpus):
    """The test a row read whole must pass to stay on the page: the lookup, every applied
    constraint and every query word, as when it was scored."""
    applied = [c for c in spec.get("constraints") or [] if _applies(c, values)]
    lookup = spec.get("lookup")
    key = spec.get("key", "id")
    q = values.get("q") if spec.get("search") else None
    search = _searcher(spec, [], corpus) if isinstance(q, str) and q.strip() else None
    query_words = search.query_words(str(q)) if search else []

    def test(row: dict) -> bool:
        if lookup and lookup in values and row.get(key) != values[lookup]:
            return False
        if not _passes(row, applied, values):
            return False
        return search is None or search.match(row, query_words) is not None

    return test


def _whole_page(spec: dict, store, out: dict, values: dict, corpus=None) -> dict:
    """Read the page's rows whole. A row removed or changed since it was scored leaves the page
    when it is gone or no longer a hit; the total and the facets stay as scored."""
    key = spec.get("key", "id")
    keys = [row[key] for row in out["items"]]
    full = {row[key]: row for row in store.find(None, [("in", key, keys)])} if keys else {}
    still_hit = _still_hit(spec, values, corpus)
    kept = [i for i, k in enumerate(keys) if k in full and still_hit(full[k])]
    out["items"] = [full[keys[i]] for i in kept]
    if "hits" in out:
        out["hits"] = [out["hits"][i] for i in kept]
    return out


def _fields_read(spec: dict, values: dict) -> list[str]:
    """Every row field an answer without a query text reads: key, constraints, facets, the
    distance and the sort."""
    fields = {spec.get("key", "id")}
    for constraint in spec.get("constraints") or []:
        fields.update(constraint["fields"])
    fields.update(spec.get("facets") or [])
    if spec.get("geo"):
        fields.update(spec["geo"])
    for part in (values.get("sort") or "").split(","):
        name = part.lstrip("-")
        if name and name not in ("relevance", "distance"):
            fields.add(name)
    return sorted(fields)


def _slim_answer(spec: dict, store, values: dict) -> dict:
    return _whole_page(spec, store, answer(spec, store.find(None, narrowing(spec, values), fields=_fields_read(spec, values)), values), values)


# A store distance and the runtime's rounded one differ by at most half a metre plus float noise, so
# any row the exact order puts among the first `reach` lies within 1 m of the store's `reach`-th.
NEAR_MARGIN_M = 2.0


def _store_form(constraint: dict, values: dict) -> tuple[str, str, object]:
    op, field, param = constraint["store"]
    return op, field, values[param]


def _store_answer(spec: dict, store, values: dict) -> dict | None:
    """A list without words answered by the store: it filters, counts, sorts or ranks by distance,
    cuts the page and counts the facets, so only the page's rows reach the runtime. The answer
    equals `answer` over every row. None: a part the store cannot do, the runtime answers."""
    if not spec.get("list"):
        return None
    applied = [c for c in spec.get("constraints") or [] if _applies(c, values)]
    if any(not c.get("store") for c in applied):
        return None
    base: list[tuple[str, str, object]] = []
    lookup = spec.get("lookup")
    if lookup and lookup in values:
        if not spec.get("lookup_store"):
            return None
        base.append(("eq", spec.get("key", "id"), values[lookup]))
    facets = spec.get("facets") or []
    near = values.get("near") if spec.get("geo") else None
    if (facets and not hasattr(store, "facets")) or (near is not None and not hasattr(store, "nearest")):
        return None
    kinds = spec.get("fields") or {}
    # without words every score is 0, and without a point every distance is missing: neither sorts
    parts = [p for p in (values.get("sort") or "").split(",") if p]
    parts = [p for p in parts if p.lstrip("-") != "relevance" and not (near is None and p.lstrip("-") == "distance")]
    filters = base + [_store_form(c, values) for c in applied]
    size = values["pageSize"]
    offset = (values["page"] - 1) * size
    ranked = near is not None and bool(parts) and parts[0] == "distance"
    if any(p.lstrip("-") == "distance" for p in parts[1 if ranked else 0:]):
        return None
    counting = None
    if facets:
        groups = {
            field: base + [_store_form(c, values) for c in applied if field not in c["fields"]] for field in facets
        }
        counting = _READS.submit(store.facets, groups)
    if ranked:
        found = store.nearest(filters, tuple(spec["geo"]), near, offset, size, _fields_read(spec, values))
    else:
        order = [(p.lstrip("-"), p.startswith("-")) for p in parts]
        found = store.page(filters, [(name, descending, kinds.get(name, "text")) for name, descending in order], offset, size)
    if found is None:
        return None
    rows, total = found
    no_words: list[str] = []
    scored = [(row, 0.0, _away(row, spec.get("geo"), near), no_words) for row in rows]
    page = _order(spec, values.get("sort"), scored)[offset:offset + size] if ranked else scored
    out: dict = {"items": [row for row, _, _, _ in page], "total": total}
    if counting is not None:
        counted = counting.result()
        if counted is None:
            return None
        out["facets"] = {
            field: [{"value": v, "count": n} for v, n in sorted(counted[field].items(), key=lambda kv: (-kv[1], kv[0].encode()))]
            for field in facets
        }
    if near is not None:
        out["hits"] = [_hit(fields, distance) for _, _, distance, fields in page]
    return _whole_page(spec, store, out, values) if ranked else out
