"""Dynamic consistency boundaries (proposal 0007): a rule across many records, checked on every write that
appends an event the boundary consults. `plan` names the instances a write touches, `check` judges one over
what the store holds plus the new events. This module never talks to a store."""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from dataclasses import dataclass, field

from shared import feel  # noqa: F401 - the rules of the model use it
from shared.errors import concurrent_write, invariant_violation

Item = tuple[str, dict]  # the CloudEvents type and the payload


@dataclass(frozen=True)
class Comparison:
    """`event.<field> = <key>`, or a literal in place of the key."""

    field: str
    key: str | None
    literal: object = None


@dataclass(frozen=True)
class Boundary:
    name: str
    keys: tuple[str, ...]
    # The keys with a static value, the same in every instance
    fixed: dict[str, str]
    # Type, name in the rules, and the criteria as alternatives of comparisons that hold together
    consults: list[tuple[str, str, list[list[Comparison]]]]
    invariants: list[tuple[str, Callable[[list, dict], bool]]]


@dataclass(frozen=True)
class Clause:
    """One event type plus the values an event of the instance carries."""

    type: str
    data: dict


@dataclass(frozen=True)
class Instance:
    boundary: Boundary
    keys: dict
    clauses: list[Clause] = field(compare=False)


BOUNDARIES: list[Boundary] = []


def _same(a, b) -> bool:
    return a == b and isinstance(a, bool) is isinstance(b, bool)


def instance(boundary: Boundary, keys: dict) -> Instance:
    return Instance(boundary, keys, [
        Clause(type_, {c.field: c.literal if c.key is None else keys[c.key] for c in conjunct})
        for type_, _, conjuncts in boundary.consults for conjunct in conjuncts])


def bound(name: str, keys: dict) -> Instance:
    """The instance a command is bound to (0007 section 8), checked whatever its events are."""
    return instance(next(b for b in BOUNDARIES if b.name == name), keys)


def belongs(found: Instance, item: Item) -> bool:
    type_, data = item
    return any(c.type == type_ and all(_same(data.get(name), value) for name, value in c.data.items()) for c in found.clauses)


def _keys(boundary: Boundary, conjunct: list[Comparison], data: dict) -> dict | None:
    """What the event gives the keys of the boundary; None when it belongs to no instance."""
    keys: dict = dict(boundary.fixed)
    for c in conjunct:
        value = data.get(c.field)
        if c.key is None:
            if not _same(value, c.literal):
                return None
        elif c.key in keys and not _same(keys[c.key], value):
            return None
        else:
            keys[c.key] = value
    return keys if all(keys.get(name) is not None for name in boundary.keys) else None


def plan(events: list[Item], of_command: Instance | None = None) -> list[Instance]:
    """Every instance the events belong to and the one of the command, once per boundary and keys (0007 section 3)."""
    out: dict[str, Instance] = {}

    def add(found: Instance) -> None:
        name = json.dumps([found.boundary.name, *(found.keys[k] for k in found.boundary.keys)])
        out.setdefault(name, found)

    if of_command is not None:
        add(of_command)
    for boundary, (type_, data) in itertools.product(BOUNDARIES, events):
        for conjunct in [c for consulted, _, conjuncts in boundary.consults if consulted == type_ for c in conjuncts]:
            keys = _keys(boundary, conjunct, data)
            if keys is not None:
                add(instance(boundary, keys))
    return list(out.values())


def check(found: Instance, stored: list[Item], new: list[Item], allowed: tuple[str, ...] = ()) -> str | None:
    """The first invariant the instance breaks with the new events; an allowed one only if it held before."""
    names = {type_: name for type_, name, _ in found.boundary.consults}

    def named(items: list[Item]) -> list[dict]:
        return [{"type": names[item[0]], "data": item[1]} for item in items if belongs(found, item)]

    before = named(stored)
    after = [*before, *named(new)]
    for name, holds in found.boundary.invariants:
        if not holds(after, found.keys) and (name not in allowed or holds(before, found.keys)):
            return name
    return None


def refuse(command: str, found: Instance, invariant: str | None, attempts: int = 0):
    """The refusal of a broken invariant, or of a write that lost every race on the boundary when none is named."""
    if invariant is None:
        return concurrent_write(command, found.boundary.name, attempts)
    return invariant_violation(command, invariant, found.boundary.name)
