"""The value words of a command's JSON Schema: what is checked when the command comes from outside, and what is not."""

from __future__ import annotations

import json
import math
from pathlib import Path

from .inputs import plain
from .model import Aggregate, Command, Findings, Model
from .runtime import values as runtime
from .runtime.values import judge

RUNTIME_SOURCE = Path(runtime.__file__).read_text()

_TYPES = ("string", "integer", "number", "boolean", "array", "object", "null")


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_count(value) -> bool:
    return _is_number(value) and value >= 0 and float(value).is_integer()


# The checked words and the values they may have
_WORDS = {
    "type": lambda v: bool(v) and all(t in _TYPES for t in (v if isinstance(v, list) else [v])),
    "enum": lambda v: isinstance(v, list) and bool(v),
    "const": lambda v: True,
    "minimum": _is_number,
    "maximum": _is_number,
    "exclusiveMinimum": _is_number,
    "exclusiveMaximum": _is_number,
    "multipleOf": lambda v: _is_number(v) and v > 0,
    "minLength": _is_count,
    "maxLength": _is_count,
    "format": lambda v: isinstance(v, str),
    "minItems": _is_count,
    "maxItems": _is_count,
    "uniqueItems": lambda v: isinstance(v, bool),
    "required": lambda v: isinstance(v, list) and all(isinstance(name, str) for name in v),
    "properties": lambda v: isinstance(v, dict),
    "items": lambda v: True,
}
# Words that narrow a value and that no generator checks
_UNCHECKED = {
    "pattern", "allOf", "anyOf", "oneOf", "not", "if", "then", "else", "$ref", "$dynamicRef", "contains", "minContains",
    "maxContains", "prefixItems", "additionalItems", "unevaluatedItems", "additionalProperties", "unevaluatedProperties",
    "patternProperties", "propertyNames", "minProperties", "maxProperties", "dependencies", "dependentRequired",
    "dependentSchemas",
}


def _admits_all(schema) -> bool:
    return schema is True or schema == {} and isinstance(schema, dict)


def _shown(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _rule_of(schema, at: str, found: Findings) -> dict:
    """The rule of a schema, with a finding per word that is not checked or has a value it cannot have."""
    if _admits_all(schema):
        return {}
    if not isinstance(schema, dict):
        found.errors.append(f"{at} has the schema {_shown(schema)}, which is none a value can have")
        return {}
    rule: dict = {}
    for word, value in schema.items():
        if word in _UNCHECKED and not _admits_all(value):
            found.warnings.append(f'{at} has "{word}", which is not checked')
        elif word == "format" and value not in ("date", "date-time"):
            found.warnings.append(f'{at} has the format "{value}", which is not checked')
        elif word in _WORDS and not _WORDS[word](value):
            found.errors.append(f'{at} has "{word}" with the value {_shown(value)}')
        elif word == "items":
            rule[word] = _rule_of(value, f"an item of {at}", found)
        elif word == "properties":
            rule[word] = {str(name): _rule_of(inner, f'"{name}" of {at}', found) for name, inner in value.items()}
        elif word in _WORDS:
            rule[word] = plain(value)
    return rule


def _asks_more(rule: dict) -> bool:
    """Whether the rule asks for more than the types the input schema checks by itself."""
    type_, properties, required = rule.get("type"), rule.get("properties"), rule.get("required")
    return bool(
        rule.keys() - {"type", "items", "properties", "required"}
        or isinstance(type_, list)
        or "items" in rule and (type_ != "array" or _asks_more(rule["items"]))
        or (properties is not None or required is not None) and type_ != "object"
        or any(name not in (properties or {}) for name in required or ())
        or any(_asks_more(inner) for inner in (properties or {}).values()))


def _planned(aggregate: Aggregate, command: Command) -> tuple[dict[str, dict], Findings]:
    found, rules = Findings(), {}
    for word, value in command.data.raw.items():
        if word not in ("type", "properties", "required") and (
                word in _WORDS or word in _UNCHECKED and not _admits_all(value)):
            found.warnings.append(f'its data has "{word}", which is not checked')
    for field in command.data:
        if not aggregate.free and field.name == aggregate.identity_field:  # the id has a rule of its own (1002)
            found.warnings += [f'the identity "{field.name}" has "{word}", which is not checked'
                               for word in field.schema if word != "type" and (word in _WORDS or word in _UNCHECKED)]
            continue
        errors = len(found.errors)
        rule = _rule_of(field.schema, f'"{field.name}"', found)
        if _asks_more(rule):
            rules[field.name] = rule
        if not field.has_default or len(found.errors) > errors:
            continue
        issues: list = []
        judge(rule, plain(field.default), (), issues)
        if issues:
            found.errors.append(f'the default {_shown(field.default)} of "{field.name}" {issues[0][1]}')
    at = f'core: command "{command.name}": '
    return rules, Findings([at + e for e in found.errors], [at + w for w in found.warnings])


def value_rules(aggregate: Aggregate, command: Command) -> dict[str, dict]:
    """What a command from outside is judged by, per field."""
    return _planned(aggregate, command)[0]


def findings(model: Model) -> Findings:
    found = Findings()
    for aggregate in model.aggregates():
        for command in aggregate.commands:
            found.add(_planned(aggregate, command)[1])
    return found
