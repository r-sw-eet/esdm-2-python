"""Process managers (proposal 0006): one step of an instance as a pure function of its stored
document and the trigger, and the one guarded update that stores the step. The engine around it
(`process_engine.py`) commits the step and sends its commands."""

from __future__ import annotations

import calendar
import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field

from .reaction import minted_from
from .values import in_utc, is_day

# an instance's position before its first applied event: below every store position, since
# EventSourcingDB numbers its first event 0
NO_POSITION = -1
# guard misses of one event step before it fails as transient: a lost race is retried, never counted
COMMIT_RACES = 16
# the stored `halted` of a live instance (null, missing or an older release's false) and of a halted one
LIVE = {"$in": [None, False]}
HALTED = {"$nin": [None, False]}
# what a step writes; the outbox, the counts, `parked` and `halted` belong to other lanes
STEP_FIELDS = ("state", "position", "retired", "retiredAt", "timers", "nextDue")


@dataclass(frozen=True)
class Emit:
    """One command of a reaction: its payload is None when the rule sends none."""

    command: str
    type: str
    identity: str | None
    payload: Callable[[dict, dict], dict | None]


@dataclass(frozen=True)
class Reaction:
    """One reaction (0006 section 2) with its compiled FEEL entries."""

    condition: Callable[[dict, dict], bool] | None = None
    set: dict[str, Callable[[dict, dict], object]] = field(default_factory=dict)
    arm: tuple[str, ...] = ()
    cancel: tuple[str, ...] = ()
    emits: tuple[Emit, ...] = ()


@dataclass(frozen=True)
class Definition:
    """One process manager; its events are named by their CloudEvents type."""

    name: str
    correlation: str
    defaults: dict
    starts: list[str]
    feed: list[str]
    timers: dict[str, dict]
    on_event: dict[str, Reaction]
    on_timer: dict[str, Reaction]
    ends: list[Callable[[dict], bool]]


@dataclass(frozen=True)
class Step:
    """The record as it is after the step, and what the step added to its outbox."""

    record: dict
    commands: list[dict]
    warnings: list[str]


@dataclass(frozen=True)
class CommitGuard:
    """What a step lands on: an event advances the position, a timer keeps it and names its arming."""

    kind: str
    position: int
    timer: str | None = None
    arming: str | None = None


def utc(moment: dt.datetime) -> dt.datetime:
    """A time without a zone is UTC; `astimezone` would read it in the zone of the process."""
    return moment.replace(tzinfo=dt.timezone.utc) if moment.tzinfo is None else moment.astimezone(dt.timezone.utc)


def iso(moment: dt.datetime) -> str:
    """UTC with milliseconds and `Z`, the form of every stored time: the texts sort like the times."""
    return utc(moment).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse(moment: str) -> dt.datetime:
    return utc(dt.datetime.fromisoformat(moment))


def add(moment: dt.datetime, value: int, unit: str) -> dt.datetime:
    """Calendar arithmetic in UTC (0006 section 7): a month later is the same day, or the month's last."""
    if unit in ("months", "years"):
        index = moment.month - 1 + value * (12 if unit == "years" else 1)
        year, month = moment.year + index // 12, index % 12 + 1
        return moment.replace(year=year, month=month, day=min(moment.day, calendar.monthrange(year, month)[1]))
    return moment + dt.timedelta(**{unit: value})


def next_due(timers: dict) -> str | None:
    return min((timer["due"] for timer in timers.values()), default=None)


def outbox_id(process: str, instance: str, trigger: str, index: int) -> str:
    """The trigger is the event's position or the timer's armingId (0006 section 6)."""
    return f"{process}:{instance}:{trigger}:{index}"


def arming_id(process: str, instance: str, timer: str, trigger: str) -> str:
    """The trigger is the event's position or the armingId of the firing timer. A replay arms with
    the same id, so the write side knows the commands of a firing it has seen."""
    return minted_from(f"{process}:{instance}:{timer}:{trigger}")


def key(definition: Definition, event: dict) -> str | None:
    """The instance an event of the feed belongs to; one without a correlation value belongs to none."""
    value = event["data"].get(definition.correlation) if event["type"] in definition.feed else None
    return None if value is None or value == "" else str(value)


def fresh(definition: Definition, instance: str) -> dict:
    """A new instance before its first step."""
    state = dict(definition.defaults)
    if definition.correlation in state:
        state[definition.correlation] = instance
    return {"_id": instance, "state": state, "position": NO_POSITION, "retired": False, "retiredAt": None,
            "timers": {}, "nextDue": None, "outbox": [], "halted": None}


def stored(definition: Definition, row: dict | None) -> dict | None:
    """A stored instance, read as a fresh one where an older release left a field out (1001 M11)."""
    if row is None:
        return None
    start = fresh(definition, row["_id"])
    record = start | {name: value for name, value in row.items() if value is not None}
    record["state"] = start["state"] | record["state"]
    record["position"] = int(record["position"])
    # a failure on its first event made this record: it applied nothing, so it waits for a start
    record["retired"] = record["retired"] or row.get("position") == NO_POSITION
    if row.get("halted") is False:
        record["halted"] = None
    if "nextDue" not in row:
        record["nextDue"] = next_due(record["timers"])
    return record


def _due(definition: Definition, name: str, state: dict, time: str) -> str | None:
    timer = definition.timers[name]
    if "at" in timer:
        value = state.get(timer["at"])
        if not isinstance(value, str):
            return None
        return f"{value}T00:00:00.000Z" if is_day(value) else in_utc(value)
    return iso(add(parse(time), timer["value"], timer["unit"]))


def _apply(definition: Definition, record: dict, reaction: Reaction | None, event: dict, time: str, trigger: str,
           at: int) -> Step:
    """Steps 1 to 6 of 0006 section 2 for a trigger at `time`; `at` is where the instance retires."""
    state, timers = record["state"], dict(record["timers"])
    commands: list[dict] = []
    warnings: list[str] = []
    if reaction is not None:
        if reaction.condition is not None and reaction.condition(state, event) is not True:
            return Step({**record, "timers": timers, "nextDue": next_due(timers)}, commands, warnings)
        state = state | {name: value(state, event) for name, value in reaction.set.items()}
        for name in reaction.cancel:
            timers.pop(name, None)
        for name in reaction.arm:
            due = _due(definition, name, state, time)
            if due is None:
                timers.pop(name, None)
                warnings.append(f"timer {name} not armed: {definition.timers[name]['at']} is no date-time")
            else:
                timers[name] = {"armingId": arming_id(definition.name, record["_id"], name, trigger), "due": due}
        for index, emit in enumerate(reaction.emits):
            payload = emit.payload(state, event)
            if payload is None:
                continue
            command_id = outbox_id(definition.name, record["_id"], trigger, index)
            if emit.identity is not None and payload.get(emit.identity) is None:
                payload = payload | {emit.identity: minted_from(command_id)}
            commands.append({"id": command_id, "command": emit.command, "type": emit.type, "data": payload})
    retired = any(holds(state) is True for holds in definition.ends)
    if retired:
        timers = {}
    return Step({**record, "state": state, "timers": timers, "nextDue": next_due(timers), "retired": retired,
                 "retiredAt": at if retired else record["retiredAt"], "outbox": [*record["outbox"], *commands]},
                commands, warnings)


def on_event(definition: Definition, record: dict | None, event: dict) -> Step | None:
    """0006 sections 3 and 4: an event of the feed, or None when the instance ignores it."""
    instance = key(definition, event)
    if instance is None or (record is not None and record["halted"] is not None):
        return None
    position = event["position"]
    if record is not None and not record["retired"]:
        if position <= record["position"]:
            return None
        current = record
    else:
        if event["type"] not in definition.starts:
            return None
        if record is not None and record["retiredAt"] is not None and position <= record["retiredAt"]:
            return None
        current = fresh(definition, instance)
    step = _apply(definition, current, definition.on_event.get(event["type"]), event["data"], event["time"],
                  str(position), position)
    return Step(step.record | {"position": position}, step.commands, step.warnings)


def on_timer(definition: Definition, record: dict | None, name: str, armed_as: str) -> Step | None:
    """0006 section 7: a firing, or None when it is stale (cancelled, armed again, retired)."""
    if record is None or record["retired"] or record["halted"] is not None:
        return None
    timer = record["timers"].get(name)
    if timer is None or timer["armingId"] != armed_as:
        return None
    others = {other: armed for other, armed in record["timers"].items() if other != name}
    return _apply(definition, {**record, "timers": others}, definition.on_timer.get(name), {}, timer["due"],
                  armed_as, record["position"])


def commit_update(step: Step, guard: CommitGuard) -> tuple[dict, dict, bool]:
    """The one guarded update of a step (0006 section 5) as filter, update and upsert: `$push` adds
    this step's commands, so no lane replaces another's outbox."""
    where: dict = {"_id": step.record["_id"], "halted": LIVE}
    if guard.kind == "event":
        where["$or"] = [{"position": {"$lt": guard.position}}, {"position": None}]
    else:
        # a null in the query matches a missing position too
        where["position"] = {"$in": [NO_POSITION, None]} if guard.position == NO_POSITION else guard.position
        # an event that waits in the inbox is older than this firing and may cancel it
        where["parked"] = {"$ne": True}
        where[f"timers.{guard.timer}.armingId"] = guard.arming
    # a firing keeps the position; a record of an older release has none, and -1 would mean that it never started
    fields = [name for name in STEP_FIELDS if guard.kind == "event" or name != "position"]
    update: dict = {"$set": {name: step.record[name] for name in fields}}
    if step.commands:
        update["$push"] = {"outbox": {"$each": step.commands}}
    if guard.kind == "event":
        update["$setOnInsert"] = {"halted": None} if step.commands else {"halted": None, "outbox": []}
    return where, update, guard.kind == "event"
