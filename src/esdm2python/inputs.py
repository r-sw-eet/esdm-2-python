"""Typed reads of a command's JSON body, shared by both Django targets.

The views read each field through `shared/inputs.py`: a missing field takes its default, while a
present field of the wrong type, or a null, is refused with 400 instead of being coerced (a
`float("abc")` was a 500) or stored (a null in a not-null column stopped the projector).
"""

from __future__ import annotations

import json

from .model import Field

INPUTS = '''"""Typed reads of a command's JSON body: a wrong type or a null answers 400, never a coercion."""

from __future__ import annotations

import math

# what every read-model store keeps exactly: a 64-bit integer, a float that holds an integer exactly
_INT_LIMIT = 2**63
_EXACT_FLOAT = 2**53


class BadInput(ValueError):
    """A command field that does not have its declared type (HTTP 400)."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message

    def body(self, command: str) -> dict:
        return {
            "error": "INVALID_INPUT",
            "message": self.message,
            "details": {"errorCode": "INVALID_INPUT", "command": command, "field": self.field},
        }


class BadBody(BadInput):
    """A command body that is not JSON: refused before the router (HTTP 400 INVALID_BODY)."""

    def __init__(self) -> None:
        super().__init__("", "The request body is not valid JSON")

    def body(self, command: str) -> dict:
        return {"error": "INVALID_INPUT", "message": self.message, "details": {"errorCode": "INVALID_BODY"}}


def body(data) -> dict:
    """The command body as an object: any other JSON value is a refused input."""
    if not isinstance(data, dict):
        raise BadInput("", "The request body must be a JSON object")
    return data


class _Missing:
    pass


MISSING = _Missing()


def _present(data: dict, name: str):
    value = data.get(name, MISSING)
    if value is None:
        raise BadInput(name, f"{name} must not be null")
    return value


def _text(name: str, value) -> str:
    if not isinstance(value, str):
        raise BadInput(name, f"{name} must be a string")
    if "\\x00" in value:
        raise BadInput(name, f"{name} must not contain a NUL character")
    return value


def _integer(name: str, value) -> int:
    if isinstance(value, float) and value.is_integer() and abs(value) < _EXACT_FLOAT:
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not -_INT_LIMIT <= value < _INT_LIMIT:
        raise BadInput(name, f"{name} must be an integer")
    return value


def _number(name: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise BadInput(name, f"{name} must be a number")
    return float(value)


def _boolean(name: str, value) -> bool:
    if not isinstance(value, bool):
        raise BadInput(name, f"{name} must be true or false")
    return value


_SCALARS = {"string": _text, "integer": _integer, "number": _number, "boolean": _boolean}


def text(data: dict, name: str, default: str = "") -> str:
    value = _present(data, name)
    return default if value is MISSING else _text(name, value)


def integer(data: dict, name: str, default: int = 0) -> int:
    value = _present(data, name)
    return default if value is MISSING else _integer(name, value)


def number(data: dict, name: str, default: float = 0.0) -> float:
    value = _present(data, name)
    return default if value is MISSING else _number(name, value)


def boolean(data: dict, name: str, default: bool = False) -> bool:
    value = _present(data, name)
    return default if value is MISSING else _boolean(name, value)


def _shaped(name: str, shape, value) -> None:
    """Check `value` against its declared type, the items of an array and the properties of an
    object at every depth; an object keeps keys it does not declare."""
    kind = shape if isinstance(shape, str) else shape["type"]
    check = _SCALARS.get(kind)
    if check is not None:
        check(name, value)
    elif kind == "array":
        if not isinstance(value, list):
            raise BadInput(name, f"{name} must be an array")
        items = shape.get("items") if isinstance(shape, dict) else None
        for index, item in enumerate(value if items is not None else []):
            if item is None:
                raise BadInput(name, f"{name}[{index}] must not be null")
            _shaped(f"{name}[{index}]", items, item)
    elif kind == "object":
        if not isinstance(value, dict):
            raise BadInput(name, f"{name} must be an object")
        for key, inner in (shape.get("properties", {}) if isinstance(shape, dict) else {}).items():
            if value.get(key) is not None:
                _shaped(f"{name}.{key}", inner, value[key])


def array(data: dict, name: str, default=None, items=None) -> list:
    value = _present(data, name)
    if value is MISSING:
        return [] if default is None else default
    _shaped(name, {"type": "array", "items": items} if items is not None else "array", value)
    return value


def obj(data: dict, name: str, default=None, properties=None) -> dict:
    value = _present(data, name)
    if value is MISSING:
        return {} if default is None else default
    _shaped(name, {"type": "object", "properties": properties} if properties is not None else "object", value)
    return value
'''

_READER = {"string": "text", "integer": "integer", "number": "number", "boolean": "boolean", "array": "array", "object": "obj"}


def read_expr(field: Field, default: str, key: str | None = None, data: str = "data") -> str:
    """The `inputs.<kind>(data, "<key>", <default>)` call that reads one field off a request body."""
    reader = _READER.get(field.json_type)
    name = key or field.name
    if reader is None:  # an untyped field passes through as sent
        return f'{data}.get("{name}", {default})'
    if reader == "array" and field.element is not None:
        return f'inputs.array({data}, "{name}", {default}, {json.dumps(input_shape(field.element), sort_keys=True)})'
    if reader == "obj" and field.nested:
        properties = {f.name: input_shape(f) for f in field.nested}
        return f'inputs.obj({data}, "{name}", {default}, {json.dumps(properties, sort_keys=True)})'
    return f'inputs.{reader}({data}, "{name}", {default})'


def input_shape(field: Field) -> str | dict:
    """A field's JSON type, with the declared items of an array and properties of an object."""
    if field.json_type == "array" and field.element is not None:
        return {"type": "array", "items": input_shape(field.element)}
    if field.json_type == "object" and field.nested:
        return {"type": "object", "properties": {f.name: input_shape(f) for f in field.nested}}
    return field.json_type


def identity_expr(name: str, data: str = "data") -> str:
    return f'inputs.text({data}, "{name}")'

