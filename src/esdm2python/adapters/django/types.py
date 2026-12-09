"""JSON-Schema types as Python: annotations and the literals the emitted code holds."""

from __future__ import annotations

from ...inputs import plain
from ...model import Field

_PY_TYPE = {"string": "str", "boolean": "bool", "integer": "int", "number": "float", "array": "list", "object": "dict"}
_ZERO = {"string": '""', "boolean": "False", "integer": "0", "number": "0", "array": "[]", "object": "{}"}


def py_type(field: Field) -> str:
    return _PY_TYPE.get(field.json_type, "object")


def default_literal(field: Field) -> str:
    """The declared default of a field, else the empty value of its type."""
    return repr(plain(field.default)) if field.has_default else _ZERO.get(field.json_type, "None")


def is_open(field: Field) -> bool:
    """Whether a value may hold content the model does not describe: every object, and whatever has no type."""
    if field.json_type == "array":
        return field.element is None or is_open(field.element)
    return field.json_type not in ("string", "boolean", "integer", "number")
