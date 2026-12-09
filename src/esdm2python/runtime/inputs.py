"""Request bodies and payloads against their declared schema (proposals 1001 M3, 1002 section 15):
a value of the wrong type, a null or a missing required field is refused, never coerced or filled in.

A schema is a JSON type with the `properties` and `required` of an object and the `items` of an array."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterator

# The largest body of a request: an event made of it fits into every store and every page of a feed.
MAX_BODY_BYTES = 1_048_576
# Objects and lists of a body inside each other: below what every JSON parser and store takes.
MAX_BODY_DEPTH = 100
# Beyond it a binary64 number no longer tells two whole numbers apart.
MAX_WHOLE = 2**53 - 1
# PostgreSQL stores no NUL, and no store a half of a surrogate pair.
_UNFIT_TEXT = re.compile("[\x00\ud800-\udfff]")


class BadInput(ValueError):
    """Input no command takes (HTTP 400); `issues` names each field by its path in the command."""

    def __init__(self, message: str, issues: list[dict] | None = None, error_code: str = "INVALID_INPUT") -> None:
        super().__init__(message)
        self.issues = issues
        self.error_code = error_code

    def details(self) -> dict:
        return {"errorCode": self.error_code, **({} if self.issues is None else {"issues": self.issues})}


# the rest of a refused body is read up to here and forgotten, or a caller that still sends never sees the answer
MAX_DRAINED_BYTES = 64 * MAX_BODY_BYTES


class TooLarge(ValueError):
    """More than the app or its event store takes (HTTP 413)."""


class BodyTooLarge(TooLarge):
    """A body beyond MAX_BODY_BYTES; `drain` reads what is left of it, after the answer."""

    def __init__(self, limit: int, drain: Callable[[], object] = lambda: None) -> None:
        super().__init__(f"The request body has more than {limit} bytes")
        self.drain = drain


def _parts(stream, left: int) -> Iterator[bytes]:
    while left > 0 and (part := stream.read(min(left, 65_536))):
        left -= len(part)
        yield part


def raw_body(environ: dict) -> bytes:
    """The body as it came, counted while it arrives, with a length or in chunks."""
    stream, stated = environ["wsgi.input"], environ.get("CONTENT_LENGTH") or ""
    chunked = "chunked" in environ.get("HTTP_TRANSFER_ENCODING", "").lower()
    whole = MAX_DRAINED_BYTES if chunked else int(stated) if stated.isdigit() else 0
    body = b"".join(_parts(stream, min(whole, MAX_BODY_BYTES + 1)))
    if len(body) > MAX_BODY_BYTES:
        rest = _parts(stream, min(whole, MAX_DRAINED_BYTES) - len(body))
        raise BodyTooLarge(MAX_BODY_BYTES, lambda: all(rest))
    if environ.get("HTTP_CONTENT_ENCODING", "").strip().lower() not in ("", "identity"):
        raise BadInput("The request body must not be compressed", error_code="INVALID_BODY")
    return body


def number(value: int | float) -> int | float:
    """A number as JSON means it: a whole one has no fraction (250.0 is 250)."""
    if isinstance(value, float):
        return int(value) if value.is_integer() and abs(value) <= MAX_WHOLE else value
    if abs(value) <= MAX_WHOLE:
        return value
    try:
        return float(value)
    except OverflowError:
        return math.inf


def plain(value):
    """A JSON value with its numbers as `number` gives them."""
    if isinstance(value, dict):
        return {name: plain(item) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return number(value) if isinstance(value, float) else value


def _read_int(text: str) -> int | float:
    return int(text) if len(text) <= 15 else number(float(text))


def loads(text: str | bytes):
    """JSON text as values, with numbers as `number` gives them."""
    return json.loads(text, parse_float=lambda found: number(float(found)), parse_int=_read_int, parse_constant=_no_number)


def _no_number(name: str):
    raise ValueError(f"{name} is no JSON")


def _unfit(body) -> str | None:
    """What no command may hold, at any depth: a list of open values instead of recursion."""
    open_values = [(body, 1)]
    while open_values:
        value, depth = open_values.pop()
        if isinstance(value, str):
            if _UNFIT_TEXT.search(value):
                return "A text of the request body holds a character no store keeps"
        elif isinstance(value, float):
            if not math.isfinite(value):
                return "A number of the request body is out of range"
        elif isinstance(value, (dict, list)):
            if depth > MAX_BODY_DEPTH:
                return _TOO_DEEP
            open_values.extend((child, depth + 1) for child in value)
            if isinstance(value, dict):
                open_values.extend((child, depth + 1) for child in value.values())
    return None


_TOO_DEEP = f"The request body is nested deeper than {MAX_BODY_DEPTH} levels"


def parse_body(raw: bytes):
    """The JSON value of a request body; one that is empty or no JSON never reaches the router."""
    try:
        body = loads(raw.decode())
    except RecursionError:
        raise BadInput(_TOO_DEEP) from None
    except ValueError:
        raise BadInput("The request body is not valid JSON", error_code="INVALID_BODY") from None
    problem = _unfit(body)
    if problem is not None:
        raise BadInput(problem)
    return body


_FITS = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool) or isinstance(v, float) and v.is_integer(),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def issues(schema: dict, value, path: tuple = ()) -> Iterator[tuple[tuple, str]]:
    """Each place where `value` breaks `schema`, in the order of the schema. Undeclared keys are
    kept, and a field without a type takes any value."""
    kind = schema.get("type")
    if kind not in _FITS:
        return
    if not _FITS[kind](value) or kind == "integer" and abs(value) > MAX_WHOLE:
        yield path, f"expected {kind}, got {'null' if value is None else type(value).__name__}"
        return
    if kind == "array" and "items" in schema:
        for index, item in enumerate(value):
            yield from issues(schema["items"], item, (*path, index))
    if kind == "object":
        required = schema.get("required", ())
        for name, inner in schema.get("properties", {}).items():
            if name in value:
                yield from issues(inner, value[name], (*path, name))
            elif name in required:
                yield (*path, name), "required"


def at(path) -> str:
    """A path as text: `branchCodes[1].name`."""
    return "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in path).lstrip(".")


def refused(found: list) -> BadInput:
    """The refusal that names every place, as (path, message), of a command's data."""
    told = [{"path": ["data", *path], "message": message} for path, message in found]
    return BadInput("The input is invalid: " + "; ".join(f"{at(i['path'])}: {i['message']}" for i in told), told)


def checked(schema: dict, data) -> dict:
    """The declared fields of a command's data, with the default of an absent one that has a default."""
    found = list(issues(schema, data))
    if found:
        raise refused(found)
    return {name: data[name] if name in data else inner["default"]
            for name, inner in schema.get("properties", {}).items() if name in data or "default" in inner}


def stated(key: str, data: dict, name: str) -> dict:
    """An optional field as its source has it: what is absent there was not stated and stays absent."""
    return {key: data[name]} if name in data else {}


def given(key: str, value) -> dict:
    """An optional field of an event from the state: what the state does not know is left out."""
    return {} if value is None else {key: value}
