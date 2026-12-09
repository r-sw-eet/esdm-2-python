"""The schema of a command's data and of an event's payload, as `shared/inputs.py` checks it."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path

from .model import Field
from .runtime import inputs as runtime

RUNTIME_SOURCE = Path(runtime.__file__).read_text()


def plain(value):
    """A default of the model as JSON writes it: a whole number without a fraction."""
    if isinstance(value, float):
        return runtime.number(value)
    if isinstance(value, list):
        return [plain(item) for item in value]
    return {key: plain(item) for key, item in value.items()} if isinstance(value, dict) else value


def schema_of(field: Field, key: Callable[[str], str] = str) -> dict:
    schema: dict = {} if field.json_type == "mixed" else {"type": field.json_type}
    if field.json_type == "array" and field.element is not None:
        schema["items"] = schema_of(field.element, key)
    if field.json_type == "object" and field.nested:
        schema |= object_schema(field.nested, key)
    if field.has_default:
        schema["default"] = plain(field.default)
    return schema


def object_schema(fields: Iterable[Field], key: Callable[[str], str] = str, any_value: str | None = None) -> dict:
    """The schema of named fields; `any_value` names the identity, whose type the write side judges."""
    fields = list(fields)
    return {
        "type": "object",
        "properties": {key(f.name): {} if f.name == any_value else schema_of(f, key) for f in fields},
        "required": [key(f.name) for f in fields if f.required and (f.name == any_value or not f.has_default)],
    }
