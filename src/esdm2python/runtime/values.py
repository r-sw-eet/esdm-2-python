"""The value words of JSON Schema, the same in every language of the family: they judge a command
that comes from outside, never one of a reaction and never a stored event."""

from __future__ import annotations

import datetime
import json
import re
from fractions import Fraction

# Beyond it a binary64 number no longer tells two whole numbers apart.
MAX_WHOLE = 2**53 - 1
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIME = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})T((?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9])(?:\.([0-9]+))?"
    r"(?:Z|([+-])([01][0-9]|2[0-3]):([0-5][0-9]))")


def same(a, b) -> bool:
    """Whether two JSON values are equal: 1 and 1.0 are one number, true is none, the order of keys does not count."""
    if isinstance(a, bool) or isinstance(b, bool) or a is None or b is None:
        return a is b
    if isinstance(a, (int, float)) or isinstance(b, (int, float)):
        return isinstance(a, (int, float)) and isinstance(b, (int, float)) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[key], b[key]) for key in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    return isinstance(a, str) and isinstance(b, str) and a == b


def _canonical(value):
    """One hashable form per JSON value, so that a long list is compared without pairs."""
    if isinstance(value, dict):
        return "object", frozenset((key, _canonical(item)) for key, item in value.items())
    if isinstance(value, list):
        return "array", tuple(_canonical(item) for item in value)
    return ("boolean" if isinstance(value, bool) else "value"), value


def is_day(text: str) -> bool:
    """A day that exists, in the years 0001 to 9999."""
    try:
        return _DAY.fullmatch(text) is not None and datetime.date.fromisoformat(text) is not None
    except ValueError:
        return False


def in_utc(text: str) -> str | None:
    """A date-time in UTC with milliseconds, the rest cut off; None when the text is none."""
    match = _TIME.fullmatch(text)
    if match is None or not is_day(match[1]):
        return None
    day, time, fraction, sign, hours, minutes = match.groups()
    offset = datetime.timedelta(hours=int(hours or 0), minutes=int(minutes or 0))
    at = datetime.datetime.fromisoformat(f"{day}T{time}")
    try:
        at = at + offset if sign == "-" else at - offset
    except OverflowError:
        return None
    return f"{at.isoformat()}.{(fraction or '')[:3].ljust(3, '0')}Z"


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


_FITS = {
    "null": lambda v: v is None,
    "boolean": lambda v: isinstance(v, bool),
    "string": lambda v: isinstance(v, str),
    "number": _is_number,
    "integer": lambda v: _is_number(v) and (isinstance(v, int) or v.is_integer()),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def same_kind(type_: str, value) -> bool:
    return _FITS[type_](value)


def _is_multiple(value, of) -> bool:
    """As decimals, the way both are written: 0.3 is a multiple of 0.1, although its binary form is not."""
    return Fraction(repr(value)) % Fraction(repr(of)) == 0


_NUMBERS = {
    "minimum": lambda v, limit: v >= limit,
    "maximum": lambda v, limit: v <= limit,
    "exclusiveMinimum": lambda v, limit: v > limit,
    "exclusiveMaximum": lambda v, limit: v < limit,
    "multipleOf": _is_multiple,
}
_TEXTS = {
    "minLength": lambda v, limit: len(v) >= limit,
    "maxLength": lambda v, limit: len(v) <= limit,
    "format": lambda v, name: is_day(v) if name == "date" else name != "date-time" or in_utc(v) is not None,
}
_LISTS = {
    "minItems": lambda v, limit: len(v) >= limit,
    "maxItems": lambda v, limit: len(v) <= limit,
    "uniqueItems": lambda v, asked: not asked or len({_canonical(item) for item in v}) == len(v),
}


def _type_fits(value, names) -> bool:
    return any(_FITS[name](value) for name in ([names] if isinstance(names, str) else names))


_ALWAYS = {
    "type": _type_fits,
    "enum": lambda v, known: any(same(v, one) for one in known),
    "const": same,
}


def broken(rule: dict, value) -> str | None:
    """The first word of the rule that the value itself breaks, without what it contains."""
    limits = _NUMBERS if _is_number(value) else _TEXTS if isinstance(value, str) else _LISTS if isinstance(value, list) else {}
    for word, holds in (_ALWAYS | limits).items():
        if word in rule and not holds(value, rule[word]):
            return f"breaks {word}: {json.dumps(rule[word], ensure_ascii=False)}"
    return None


def judge(rule: dict, value, path: tuple = (), issues: list | None = None):
    """The value with its date-times in UTC; what breaks the rule goes to `issues` as (path, message)."""
    issues = [] if issues is None else issues
    message = broken(rule, value)
    if message is not None:
        issues.append((path, message))
        return value
    if isinstance(value, str) and rule.get("format") == "date-time":
        return in_utc(value)
    if isinstance(value, list) and "items" in rule:
        return [judge(rule["items"], item, (*path, index), issues) for index, item in enumerate(value)]
    if not isinstance(value, dict):
        return value
    issues.extend(((*path, name), "is required") for name in rule.get("required", ()) if name not in value)
    known = rule.get("properties", {})
    return {name: judge(known[name], item, (*path, name), issues) if name in known else item for name, item in value.items()}


def unkept(value) -> str | None:
    """Why an open value would not come back from the stores as it was sent, or None. No recursion."""
    open_values = [value]
    while open_values:
        item = open_values.pop()
        if _is_number(item) and abs(item) > MAX_WHOLE:
            return "a number beyond 2^53 is not kept"
        if isinstance(item, dict):
            for key in item:
                if key.startswith("$") or key in ("__proto__", "_bsontype"):
                    return f'the key "{key}" is not kept'
            open_values.extend(item.values())
        elif isinstance(item, list):
            open_values.extend(item)
    return None
