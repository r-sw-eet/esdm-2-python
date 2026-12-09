"""FEEL values at run time (proposal 0002): null goes through every operation, two types do not
compare, and a predicate holds only when it is true."""

from __future__ import annotations

import datetime
import math
import re

_MOMENT = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?(?:(Z)|([+-])([01]\d|2[0-3]):([0-5]\d))?)?",
    re.ASCII)


def _kind(value) -> str | None:
    """The FEEL type of a value; a boolean is no number."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    return "list" if isinstance(value, (list, tuple)) else "context"


def holds(value) -> bool:
    """The result of a guard, an invariant or a condition: null is not true."""
    return value is True


def and_(a, b):
    if a is False or b is False:
        return False
    return True if a is True and b is True else None


def or_(a, b):
    if a is True or b is True:
        return True
    return False if a is False and b is False else None


def not_(value):
    return not value if isinstance(value, bool) else None


def _same(a, b) -> bool:
    if _kind(a) != _kind(b):
        return False
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[key], b[key]) for key in a)
    return a == b


def eq(a, b):
    """Null equals null and nothing else; between two types the answer is null."""
    if a is None or b is None:
        return a is None and b is None
    return _same(a, b) if _kind(a) == _kind(b) else None


def ne(a, b):
    return not_(eq(a, b))


def _ordered(a, b) -> bool:
    return _kind(a) == _kind(b) and _kind(a) in ("number", "string")


def lt(a, b):
    return a < b if _ordered(a, b) else None


def le(a, b):
    return a <= b if _ordered(a, b) else None


def gt(a, b):
    return a > b if _ordered(a, b) else None


def ge(a, b):
    return a >= b if _ordered(a, b) else None


def within(value, items, equal=eq) -> bool:
    """`x in [p, q]`: true or false, never null; a null matches a null item only."""
    return any(equal(value, item) is True for item in items)


def _result(value: float):
    """A binary64 result as JSON writes it: a whole number without a fraction, null when not finite."""
    if not math.isfinite(value):
        return None
    return int(value) if value.is_integer() and abs(value) < 2**53 else value


def _binary64(value) -> float:
    try:
        return float(value)
    except OverflowError:
        return math.inf


def _numeric(a, b, compute):
    if _kind(a) != "number" or _kind(b) != "number":
        return None
    try:
        return _result(compute(_binary64(a), _binary64(b)))
    except ZeroDivisionError:
        return None


def add(a, b):
    return _numeric(a, b, lambda x, y: x + y)


def sub(a, b):
    return _numeric(a, b, lambda x, y: x - y)


def mul(a, b):
    return _numeric(a, b, lambda x, y: x * y)


def div(a, b):
    """A zero divisor gives null."""
    return _numeric(a, b, lambda x, y: x / y)


def neg(value):
    return sub(0, value)


def path(target, name: str):
    return target.get(name) if isinstance(target, dict) else None


def every(items, test):
    """True when every item holds, false when one does not, else null."""
    if _kind(items) != "list":
        return None
    result = True
    for item in items:
        result = and_(result, test(item))
    return result


def some(items, test):
    if _kind(items) != "list":
        return None
    result = False
    for item in items:
        result = or_(result, test(item))
    return result


def filter_(items, test):
    return [item for item in items if holds(test(item))] if _kind(items) == "list" else None


def count(items):
    return len(items) if _kind(items) == "list" else None


def sum_(items):
    """In list order as binary64; the sum of nothing is 0. The builtin sum compensates its errors."""
    if _kind(items) != "list":
        return None
    total = 0
    for item in items:
        total = add(total, item)
    return total


def list_contains(items, value, equal=eq):
    return within(value, items, equal) if _kind(items) == "list" else None


def starts_with(text, part):
    return text.startswith(part) if isinstance(text, str) and isinstance(part, str) else None


def ends_with(text, part):
    return text.endswith(part) if isinstance(text, str) and isinstance(part, str) else None


def contains(text, part):
    return part in text if isinstance(text, str) and isinstance(part, str) else None


def _moment(value) -> tuple[datetime.datetime, bool] | None:
    """The UTC moment of a date or date-time text and whether it has a time of day."""
    match = _MOMENT.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    year, month, day, hour, minute, second, fraction, _, sign, hours, minutes = match.groups()
    offset = datetime.timedelta(hours=int(hours or 0), minutes=int(minutes or 0))
    try:
        at = datetime.datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0),
                               int((fraction or "0")[:3].ljust(3, "0")) * 1000)
        return (at + offset if sign == "-" else at - offset), hour is not None
    except (ValueError, OverflowError):
        return None


def date(value):
    """The day of a date or date-time text, in UTC; null for a day that does not exist."""
    at = _moment(value)
    return None if at is None else at[0].date().isoformat()


def _instants(a, b) -> tuple[datetime.datetime, datetime.datetime] | None:
    """The instants of two texts of which one is declared as a date or a date-time; a date is its midnight in UTC."""
    x, y = _moment(a), _moment(b)
    return None if x is None or y is None else (x[0], y[0])


def eq_time(a, b):
    """A text that is no date equals the same text only, and has no order."""
    at = _instants(a, b)
    return eq(a, b) if at is None else at[0] == at[1]


def ne_time(a, b):
    return not_(eq_time(a, b))


def lt_time(a, b):
    at = _instants(a, b)
    return None if at is None else at[0] < at[1]


def le_time(a, b):
    at = _instants(a, b)
    return None if at is None else at[0] <= at[1]


def gt_time(a, b):
    return lt_time(b, a)


def ge_time(a, b):
    return le_time(b, a)


def shift(value, days: int):
    """A date stays a date; a date-time keeps its time of day, in UTC with milliseconds."""
    at = _moment(value)
    if at is None:
        return None
    try:
        moved = at[0] + datetime.timedelta(days=days)
    except OverflowError:
        return None
    return moved.isoformat(timespec="milliseconds") + "Z" if at[1] else moved.date().isoformat()


def today() -> str:
    return now()[:10]


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def given(name: str, value) -> dict:
    """A mapped optional field: a null states nothing, so the field is left out."""
    return {} if value is None else {name: value}
