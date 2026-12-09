"""The pure steps of the conformance runner (../esdm-extensions/conformance/README.md): capture,
normalize, compare. An answer is compared by its JSON text, so 10.0 is not 10."""

from __future__ import annotations

import json
import re
from fnmatch import translate
from typing import Any


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def rows_of(answer: Any) -> list:
    """The rows of a query answer: the `items` of 0008, or a bare list."""
    if isinstance(answer, dict):
        answer = answer.get("items")
    return answer if isinstance(answer, list) else []


def capture(captures: dict[str, str], step: dict, answer: Any) -> dict[str, str]:
    """Step 4: the captures after a step. A POST without `capture` keeps its id under its own name."""
    taken = set(captures.values())
    if "get" not in step:
        found = answer.get("id") if isinstance(answer, dict) else None
        if not isinstance(found, str) or ("capture" not in step and found in taken):
            return captures
        return {**captures, step.get("capture", step["name"]): found}
    if "capture" not in step:
        return captures
    rows = sorted((row for row in rows_of(answer) if isinstance(row, dict)), key=canonical)
    values = (row.get(step.get("capture_field", "id")) for row in rows)
    free = next((value for value in values if isinstance(value, str) and value not in taken), None)
    return captures if free is None else {**captures, step["capture"]: free}


def _camel(name: str) -> str:
    return re.sub("_([a-z0-9])", lambda found: found.group(1).upper(), name)


def _mask(value: Any, names: dict[str, str]) -> Any:
    if isinstance(value, str):
        return names.get(value, value)
    if isinstance(value, dict):
        return {_camel(name): _mask(item, names) for name, item in value.items()}
    if isinstance(value, list):
        return [_mask(item, names) for item in value]
    return value


def normalize(endpoint: str, is_sorted: bool, captures: dict[str, str], body: Any) -> Any:
    """Step 6: the body as the golden file holds it; `is_sorted` when its query declares a sort (0008)."""
    names = {value: f"«{name}»" for name, value in captures.items()}
    if endpoint == "GET _dev/events":
        return [{
            "aggregate": str(row.get("aggregate") or "").lower(),
            "aggregateId": names.get(row.get("aggregate_id"), row.get("aggregate_id")),
            "event": str(row.get("event") or "").rsplit(".", 1)[-1].replace("_", "-").lower(),
            "playhead": row.get("playhead"),
            "payload": _mask(row.get("payload"), names),
        } for row in (body if isinstance(body, list) else [])]
    masked = _mask(body, names)
    if isinstance(masked, list):
        return sorted(masked, key=canonical)
    if not is_sorted and isinstance(masked, dict) and isinstance(masked.get("items"), list):
        return {**masked, "items": sorted(masked["items"], key=canonical)}
    return masked


def _fields(path: str, value: Any) -> dict[str, str]:
    if isinstance(value, dict) and value:
        return {p: v for name, item in value.items() for p, v in _fields(f"{path}.{name}" if path else name, item).items()}
    if isinstance(value, list) and value:
        return {p: v for n, item in enumerate(value) for p, v in _fields(f"{path}[{n}]", item).items()}
    return {path: canonical(value)}


def _masked(registry: list[dict], target: str, record: str, field: str) -> bool:
    return any(("targets" not in entry or target in entry["targets"])
               and re.match(translate(entry["endpoint"]), record) and re.match(translate(entry["field"]), field)
               for entry in registry)


def compare(golden: list[dict], got: list[dict], registry: list[dict], target: str) -> dict:
    """Step 7: every field that differs, matched by kind and key; a missing or extra record is never masked."""
    answers = {(one["kind"], one["key"]): one for one in got}
    expected = {(one["kind"], one["key"]): one for one in golden}
    divergences = []
    for name, want in expected.items():
        have = answers.get(name)
        if have is None:
            divergences.append({"record": name[1], "field": "record", "golden": "present", "got": "absent", "masked": False})
            continue
        theirs = _fields("", {"status": want["status"], "body": want["body"]})
        mine = _fields("", {"status": have["status"], "body": have["body"]})
        for field in {**theirs, **mine}:
            a, b = theirs.get(field, "absent"), mine.get(field, "absent")
            if a != b:
                divergences.append({"record": name[1], "field": field, "golden": a, "got": b,
                                    "masked": _masked(registry, target, name[1], field)})
    divergences += [{"record": key, "field": "record", "golden": "absent", "got": "present", "masked": False}
                    for kind, key in answers if (kind, key) not in expected]
    divergences.sort(key=lambda one: (one["record"], one["field"]))
    return {"passed": all(one["masked"] for one in divergences), "divergences": divergences}
