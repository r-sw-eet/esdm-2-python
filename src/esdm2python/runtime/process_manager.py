"""Process managers (proposal 0006), store-neutral.

One instance per correlation key. Each reaction runs as one step (0006 §2) whose result - the
new state, the armed timers, the position, the retirement and the commands to send - is one
record that the store writes in a single atomic write (§5). Commands are sent after that write
and leave the record's outbox once the target accepted or rejected them (§6).

A definition is a dict emitted per process manager (see the generated `process_managers.py`);
a store offers load(key), due(now), with_outbox(), with_parked(), the inbox of halted
instances: park(key, event), parked(key), unpark(key, position), and one targeted write per lane,
never a whole record: commit(record, commands, guard), strike(record), forgive(key, step) for the
step lanes, sent(key, id), fail(key, id), halt(key, halted) for dispatch, mark_parked(key),
unmark_parked(key) for the inbox, repair(key, pull, timers) for ops. save(record) is left to the
boot migration of older records.
"""

from __future__ import annotations

import calendar
import contextlib
import datetime as dt
import logging
import time
import traceback
import uuid
from typing import Callable

from dataclasses import asdict, dataclass

from .subscriptions import STOP_SIGNALS, EventRef, HaltedProcess, error_text, halt_process

DETERMINISTIC_ATTEMPTS = 3
# rereads of an instance another worker moved while an event step ran, before the event fails transient
COMMIT_RACES = 16

log = logging.getLogger("process_managers")


def _utc(moment: dt.datetime) -> dt.datetime:
    # a naive time from a store is UTC; astimezone would read it in the process time zone
    return moment.replace(tzinfo=dt.timezone.utc) if moment.tzinfo is None else moment.astimezone(dt.timezone.utc)


def _iso(moment: dt.datetime) -> str:
    """UTC with milliseconds and `Z`, the one form every stored time takes: the texts sort like the times."""
    return _utc(moment).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse(moment: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(str(moment).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def add(moment: dt.datetime, value: int, unit: str) -> dt.datetime:
    """Calendar arithmetic, as the core schema asks: a month is a month, not 30 days."""
    unit = unit.rstrip("s")
    if unit in ("second", "minute", "hour", "day", "week"):
        return moment + dt.timedelta(**{unit + "s": value})
    months = value * (12 if unit == "year" else 1)
    if unit not in ("month", "year"):
        raise ValueError(f"unknown timer unit {unit!r}")
    index = moment.month - 1 + months
    year, month = moment.year + index // 12, index % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def _clock() -> dict:
    now = dt.datetime.now(dt.timezone.utc)
    return {"now": _iso(now), "today": now.date().isoformat()}


# an instance's position before its first applied event: below every store position (EventSourcingDB
# numbers its first event 0), so the retry of a failed first event applies it
NO_POSITION = -1

# the stored instance document (blueprint section 7): these fields and no others
FIELDS = ("_id", "state", "position", "retired", "retiredAt", "timers", "nextDue", "outbox", "halted", "failures",
          "stepFailures", "failingStep", "parked")


@dataclass(frozen=True)
class Reaction:
    """One reaction of a process manager (0006 section 2), its compiled FEEL entries."""

    condition: Callable | None = None
    set: dict | None = None
    arm: tuple = ()
    cancel: tuple = ()
    emits: tuple = ()
    types: dict | None = None
    emit: dict | None = None


@dataclass(frozen=True)
class Definition:
    """One process manager as the engine reads it (0006): the compiled reactions, timers and
    end conditions; a store offers load(key), save(record), due(now), with_outbox(), with_parked()."""

    name: str
    correlation: str
    defaults: dict
    starts: list
    feed: list
    timers: dict
    on_event: dict
    on_timer: dict
    ends: list

    def reaction(self, name: str | None, timer: str | None = None) -> Reaction | None:
        """The reaction a trigger arms: an event name or a timer name, its own object each time."""
        table = self.on_timer if timer is not None else self.on_event
        found = table.get(timer if timer is not None else name)
        return None if found is None else (found if isinstance(found, Reaction) else Reaction(**found))


@dataclass(frozen=True)
class Step:
    """The result of one step (0006 section 2): the record as it is to be stored, and the
    commands the step added to its outbox."""

    record: dict
    commands: list


@dataclass(frozen=True)
class InstanceDoc:
    """The stored instance document (blueprint section 7); `failures`, `stepFailures`,
    `failingStep` and `parked` are absent from the stored form while None."""

    _id: str
    state: dict
    position: int
    retired: bool
    retiredAt: int | None
    timers: dict
    nextDue: str | None
    outbox: list
    halted: dict | str | None
    failures: int | None = None
    stepFailures: int | None = None
    failingStep: str | None = None
    parked: bool | None = None


# fields a document holds only while they mean something
_ABSENT_WHEN_NONE = ("failures", "stepFailures", "failingStep", "parked")

# what a step commit writes; the outbox only grows by the step's commands, the rest belongs to other lanes
STEP_FIELDS = ("state", "position", "retired", "retiredAt", "timers", "nextDue")
STRIKE_FIELDS = ("stepFailures", "failingStep", "halted", "parked")
# `halted: false` from an older release is live, like null or a missing field
LIVE = {"halted": {"$in": [None, False]}}
HALTED = {"halted": {"$nin": [None, False, ""]}}


@dataclass(frozen=True)
class CommitGuard:
    """What a step commit lands on: an event step on an instance behind the event's position (or
    a new one), a timer step on the position it was computed from with its timer still armed."""

    kind: str  # "event" or "timer"
    position: int
    timer: str | None = None
    arming: str | None = None


def commit_update(record: dict, commands: list, guard: CommitGuard) -> tuple[dict, dict, bool]:
    """The one guarded update of a step commit (filter, update, upsert): the step's own fields
    set, its new commands appended to the outbox, nothing another lane owns written."""
    doc = document(record)
    if guard.kind == "event":
        where = {"_id": doc["_id"], "$or": [{"position": {"$lt": guard.position}}, {"position": None}], **LIVE}
    else:
        # a record stored without a position (or a null one) reads as NO_POSITION
        at = {"$in": [NO_POSITION, None]} if guard.position == NO_POSITION else guard.position
        where = {"_id": doc["_id"], "position": at, f"timers.{guard.timer}.armingId": guard.arming, **LIVE}
    update: dict = {"$set": {field: doc[field] for field in STEP_FIELDS}, "$setOnInsert": {"halted": None}}
    if commands:
        update["$push"] = {"outbox": {"$each": [dict(entry) for entry in commands]}}
    else:
        update["$setOnInsert"]["outbox"] = []
    return where, update, guard.kind == "event"


def committed(current: dict | None, record: dict, commands: list, guard: CommitGuard) -> dict | None:
    """`commit_update` on a record held in memory: the stored record after the commit, None on a guard miss."""
    if current is not None and current.get("halted"):
        return None
    position = NO_POSITION if current is None or current.get("position") is None else int(current["position"])
    if guard.kind == "event":
        if current is not None and position >= guard.position:
            return None
    elif (current is None or position != guard.position
          or current["timers"].get(guard.timer, {}).get("armingId") != guard.arming):
        return None
    base = current if current is not None else {"_id": record["_id"], "outbox": [], "halted": None}
    doc = document(record)
    return {**base, **{field: doc[field] for field in STEP_FIELDS},
            "outbox": [*base["outbox"], *(dict(entry) for entry in commands)]}


def repair_update(key: str, pull: str | None = None, timers: dict | None = None) -> tuple[dict, dict]:
    """`ops retry-instance` and `ops skip-instance` on a halted instance (filter, update): live
    again with fresh counts, less the skipped outbox command or with the skipped arming dropped."""
    update: dict = {"$set": {"halted": None}, "$unset": {"failures": "", "stepFailures": "", "failingStep": ""}}
    if pull is not None:
        update["$pull"] = {"outbox": {"id": pull}}
    if timers is not None:
        update["$set"] |= {"timers": timers, "nextDue": next_due_text({"timers": timers})}
    return {"_id": key, **HALTED}, update


def strike_update(record: dict) -> tuple[dict, dict]:
    """The failure handler's write of a failed step (filter, update; upserted): its count, a halt
    and the parking it brought; a first event's failure creates the instance as it was."""
    doc = document(record)
    fields = {field: doc[field] for field in STRIKE_FIELDS if doc.get(field)}
    fresh = {field: value for field, value in doc.items() if field != "_id" and field not in fields}
    return {"_id": doc["_id"]}, {"$set": fields, "$setOnInsert": fresh}


class RecordWrites:
    """The lanes' writes for a store whose `save` of a whole record cannot interleave with
    another write (one in memory): each is a read and a write of only the fields it owns."""

    def _read(self, key: str) -> dict | None:
        return self.load(key)

    def _write(self, record: dict) -> None:
        self.save(record)

    def _change(self, key: str, change) -> bool:
        current = self._read(key)
        changed = None if current is None else change(current)
        if changed is not None:
            self._write(changed)
        return changed is not None

    def commit(self, record: dict, commands: list, guard: CommitGuard) -> bool:
        row = committed(self._read(record["_id"]), record, commands, guard)
        if row is not None:
            self._write(row)
        return row is not None

    def strike(self, record: dict) -> None:
        current = self._read(record["_id"])
        fields = strike_update(record)[1]["$set"]
        self._write({**(current or record), **fields})

    def forgive(self, key: str, step: str) -> None:
        self._change(key, lambda row: _drop(row, "stepFailures", "failingStep") if row.get("failingStep") == step
                     else None)

    def sent(self, key: str, command_id: str) -> bool:
        def pull(row: dict) -> dict | None:
            if all(e["id"] != command_id for e in row["outbox"]):
                return None
            return _drop({**row, "outbox": [e for e in row["outbox"] if e["id"] != command_id]}, "failures")
        return self._change(key, pull)

    def fail(self, key: str, command_id: str) -> int | None:
        counted: list = []

        def count(row: dict) -> dict | None:
            if row.get("halted") or all(e["id"] != command_id for e in row["outbox"]):
                return None
            counted.append((row.get("failures") or 0) + 1)
            return {**row, "failures": counted[0]}
        self._change(key, count)
        return counted[0] if counted else None

    def halt(self, key: str, halted: dict) -> bool:
        return self._change(key, lambda row: None if row.get("halted") else {**row, "halted": halted})

    def mark_parked(self, key: str) -> None:
        self._change(key, lambda row: {**row, "parked": True})

    def unmark_parked(self, key: str) -> None:
        self._change(key, lambda row: _drop(row, "parked"))

    def repair(self, key: str, pull: str | None = None, timers: dict | None = None) -> bool:
        def repaired(row: dict) -> dict | None:
            if not row.get("halted"):
                return None
            row = {**_drop(row, "failures", "stepFailures", "failingStep"), "halted": None}
            if pull is not None:
                row["outbox"] = [e for e in row["outbox"] if e["id"] != pull]
            if timers is not None:
                row |= {"timers": timers, "nextDue": next_due_text({"timers": timers})}
            return row
        return self._change(key, repaired)


def _drop(row: dict, *fields: str) -> dict:
    return {name: value for name, value in row.items() if name not in fields}


def new_record(definition: Definition, key: str) -> dict:
    """A new instance before its first step."""
    state = dict(definition.defaults)
    if definition.correlation in state:
        state[definition.correlation] = key
    return {"_id": key, "state": state, "position": NO_POSITION, "retired": False, "retiredAt": None, "timers": {},
            "nextDue": None, "outbox": [], "halted": None}


def stored(row: dict | None, defaults: dict | None = None) -> dict | None:
    """A stored instance as the engine reads it: a field an older release left out reads as a new
    instance's, and the shapes this engine wrote before section 7 read as their section 7 meaning."""
    if row is None:
        return None
    key = str(row["_id"]) if "_id" in row else str(row.get("key", ""))
    record = new_record(Definition("", "", defaults or {}, [], [], {}, {}, {}, []), key)
    record["state"] = {**record["state"], **(row.get("state") or {})}
    for field in ("position", "retired", "retiredAt", "timers", "outbox", "halted"):
        if row.get(field) is not None:
            record[field] = row[field]
    record["position"] = int(record["position"])
    if record["halted"] is False:  # live, like null; never written back
        record["halted"] = None
    record["outbox"] = [{"id": e["id"], "command": e["command"], "type": e.get("type") or e["command"],
                         "data": e.get("data") or {}} for e in record["outbox"]]
    # before section 7 this engine counted the head command on the entry (`strikes`) and steps in `failures`
    older = any(field in row for field in ("manager", "pending", "next_due"))
    head = (row.get("outbox") or [{}])[0]
    failures = head.get("strikes") if older else row.get("failures")
    if failures:
        record["failures"] = int(failures)
    if row.get("stepFailures") and row.get("failingStep"):
        record["stepFailures"], record["failingStep"] = int(row["stepFailures"]), str(row["failingStep"])
    if row.get("parked"):
        record["parked"] = True
    record["nextDue"] = next_due_text(record)
    return record


def document(record: dict) -> dict:
    """The document a save writes: the section 7 fields, `nextDue` from the timers, the optional
    counts only while they count."""
    doc = asdict(InstanceDoc(**{name: record.get(name) for name in FIELDS} | {"nextDue": next_due_text(record)}))
    for field in _ABSENT_WHEN_NONE:
        if not doc[field]:
            del doc[field]
    return doc


def _arm(definition: Definition, state: dict, name: str, trigger_time: dt.datetime) -> tuple | None:
    """The timer's entry to arm, or None when its `at` state field is null (0006 section 2)."""
    timer = definition.timers[name]
    if "at" in timer:
        value = state.get(timer["at"])
        if value is None:
            print(f"process manager {definition.name}: {timer['at']} is null, timer {name} is not armed",
                  flush=True)
            return None
        due = _parse(value)
    else:
        due = add(_utc(trigger_time), timer["value"], timer["unit"])
    return {"armingId": str(uuid.uuid4()), "due": _iso(due)}


def step(definition: Definition, record: dict, reaction: Reaction | None, event: dict | None, trigger: str,
         trigger_time: dt.datetime) -> Step:
    """0006 §2 steps 1 to 6 as a pure function of the record: nothing of it is mutated, the new
    record and the commands the step added come back."""
    clock = _clock()
    data = event or {}
    state = {**record["state"]}
    timers = {**record["timers"]}
    outbox = list(record["outbox"])
    commands = []
    if reaction is not None and reaction.condition is not None and \
            reaction.condition(record["state"], data, **clock) is not True:
        return Step({**record, "state": state, "timers": timers, "outbox": outbox}, commands)
    if reaction is not None:
        changes = {name: value(record["state"], data, **clock) for name, value in (reaction.set or {}).items()}
        state = {**state, **changes}
        for name in reaction.cancel:
            timers.pop(name, None)
        for name in reaction.arm:
            armed = _arm(definition, state, name, trigger_time)
            if armed is not None:
                timers[name] = armed
        types = reaction.types or {}
        for index, command in enumerate(reaction.emits):
            emit = reaction.emit or {}
            payload = emit[command](state, data, **clock) if command in emit else None
            if payload is not None:
                command_id = outbox_id(definition.name, record["_id"], trigger, index)
                entry = {"id": command_id, "command": command, "type": types.get(command, command), "data": payload}
                commands.append(entry)
                outbox.append(entry)
    retired = any(end(state, **clock) is True for end in definition.ends)
    if retired:
        timers = {}
    new_record = {**record, "state": state, "timers": timers, "outbox": outbox, "retired": retired}
    if not timers:
        new_record = {**new_record, "nextDue": None}
    return Step(new_record, commands)


def _now() -> str:
    return _iso(dt.datetime.now(dt.timezone.utc))


def halted_entry(record: dict) -> dict | None:
    """The halt of an instance as stored (1001 M11), also for an older document whose `halted`
    is `true` or a bare error text."""
    halted = record.get("halted")
    if not halted:
        return None
    if isinstance(halted, dict):
        return halted
    head = record["outbox"][0] if record.get("outbox") else None
    return {"command": {"id": head["id"], "type": head["command"]} if head else None, "event": None,
            "error": halted if isinstance(halted, str) else "unknown", "attempts": DETERMINISTIC_ATTEMPTS,
            "since": _now()}


def _guarded(definition: Definition, store, record: dict, run, step: str, halted_on: dict,
             trigger: dict | None = None) -> Step:
    """0006 §8: a failing step counts on the instance under its own name (`failingStep`); a failure
    of another step starts again at one, and DETERMINISTIC_ATTEMPTS failures of one step halt the
    instance, never skip. The outbox count (`failures`) is not touched. The event it halted on
    waits first in its inbox, so a retry feeds it again first."""
    snapshot = {**record, "state": dict(record["state"]), "timers": dict(record["timers"]),
                "outbox": [dict(e) for e in record["outbox"]]}
    try:
        return run(snapshot)
    except BaseException as error:  # whatever a step throws counts here; a stop is the lane's to judge
        if isinstance(error, STOP_SIGNALS):
            raise
        same = record.get("failingStep") == step
        record = {**record, "stepFailures": (record.get("stepFailures") or 0) + 1 if same else 1, "failingStep": step}
        if record["stepFailures"] >= DETERMINISTIC_ATTEMPTS:
            halt_process(definition.name, record, error_text(error), record["stepFailures"],
                         event=halted_on)
            if trigger is not None:
                store.park(record["_id"], _stored_item(trigger))
                record["parked"] = True
        else:
            traceback.print_exc()
        raise _Retry(record) from error


class _Retry(Exception):
    def __init__(self, record: dict) -> None:
        super().__init__("step failed")
        self.record = record


class FeedAgain(Exception):
    """A step failed and the instance has not halted yet: the instance counted the failure, so
    the subscription feeds the event again under its backoff without counting it twice."""

    transient = True


def handle(definition: Definition, store, event: dict) -> None:
    """The subscription's handle of `pm_<name>_1` (1001 M11): one event for its instance."""
    if not on_event(definition, store, event):
        raise FeedAgain(f"process manager {definition.name}: step on event {event['position']} failed")


def _stored_item(event: dict) -> dict:
    moment = event.get("time")
    return {**event, "time": _iso(moment) if isinstance(moment, dt.datetime) else moment}


def _loaded_item(item: dict) -> dict:
    moment = item.get("time")
    return {**item, "time": _parse(moment) if isinstance(moment, str) else moment}


def key(definition: Definition, event: dict) -> str | None:
    """The instance an event belongs to, None when it feeds no instance: a keyed feed runs
    different instances side by side and the events of one instance in order."""
    if event["name"] not in definition.feed:
        return None
    raw_key = (event.get("data") or {}).get(definition.correlation)
    return None if raw_key is None else str(raw_key)


key_of = key


def outbox_id(process: str, instance: str, trigger: str, index: int) -> str:
    """The id of one outbox command: the process, the instance, its trigger (the event's position
    or the timer's armingId) and the index (0006 section 6)."""
    return f"{process}:{instance}:{trigger}:{index}"


def _guard_for(guard, key: str):
    if guard is None:
        return contextlib.nullcontext()
    shared = hasattr(guard, "__enter__") and not isinstance(guard, type)  # one lock for every instance
    return guard if shared else guard(key)


def _event_id(event: dict) -> str:
    return str(event.get("id", event["position"]))


def park(store, record: dict, event: dict) -> None:
    """Keep an event for a halted instance, or one whose inbox still waits, in its inbox: the
    feed moves on, the event is stored, not passed over (1002 §12). The instance is marked
    `parked` until its inbox drains."""
    store.park(record["_id"], _stored_item(event))
    if not record.get("parked"):
        record["parked"] = True
        store.mark_parked(record["_id"])


class CommitRaced(Exception):
    """Other workers moved the instance under COMMIT_RACES commits of one event: the event is fed
    again, a race never counts toward a halt."""

    transient = True


def on_event(definition: Definition, store, event: dict) -> bool:
    """Feed one event (`id`, `position`, `name`, `data`, `time`). False when it must be fed again."""
    instance = key(definition, event)
    if instance is None:
        return True
    for _ in range(COMMIT_RACES):
        record = store.load(instance)
        if record is not None and (record.get("halted") or record.get("parked")):
            park(store, record, event)
            return True
        applied = _apply(definition, store, instance, record, event)
        if applied is not None:
            return applied
    raise CommitRaced(f"process manager {definition.name}: instance {instance} moved under {COMMIT_RACES} "
                      f"commits of event {event['position']}")


def _apply(definition: Definition, store, instance: str, record: dict | None, event: dict) -> bool | None:
    """Apply one event to the record as loaded: False when it must be fed again, None when another
    worker changed the instance first, so the caller rereads it and applies the event again."""
    starts = event["name"] in definition.starts
    if record is None or record["retired"]:
        if not starts:
            return True  # no live instance: ignored (0006 §3)
        if record is not None and record["retiredAt"] is not None and event["position"] <= record["retiredAt"]:
            return True  # a redelivery never revives a retired instance
        kept = {f: record[f] for f in ("stepFailures", "failingStep", "parked") if record and f in record}
        record = {**new_record(definition, instance), **kept}
    elif event["position"] <= record["position"]:
        return True  # applied before: idempotency by position (0006 §4)

    reaction = definition.reaction(event["name"])
    position = event["position"]

    def run(snapshot: dict) -> Step:
        outcome = step(definition, snapshot, reaction, event["data"], str(position), event["time"])
        snapshot = outcome.record
        snapshot["position"] = position
        if snapshot["retired"] and snapshot["retiredAt"] is None:
            snapshot["retiredAt"] = position
        return Step(snapshot, outcome.commands)

    halted_on = {"id": _event_id(event), "type": event.get("type") or event["name"]}
    try:
        done = _guarded(definition, store, record, run, "event:" + _event_id(event), halted_on, event)
    except _Retry as retry:  # a record the first event created is stored too: its halt shows
        store.strike(retry.record)
        return bool(retry.record.get("halted"))
    if not store.commit(done.record, done.commands, CommitGuard("event", position)):
        return None
    if record.get("stepFailures"):
        store.forgive(instance, "event:" + _event_id(event))
    return True


def drain_inbox(definition: Definition, store, guard=None) -> bool:
    """Feed the inbox of every instance that runs again (after `ops retry-instance` or
    `ops skip-instance`) and has sent its outbox, oldest event first. True when one was fed."""
    busy = False
    for record in store.with_parked():
        if record.get("halted") or record["outbox"]:
            continue
        with _guard_for(guard, record["_id"]):
            races = 0
            while races < COMMIT_RACES:
                current = store.load(record["_id"])
                if current is None or current.get("halted") or current["outbox"] or not current.get("parked"):
                    break
                items = store.parked(current["_id"])
                if not items:
                    store.unmark_parked(current["_id"])
                    if store.parked(current["_id"]):  # an event parked between the read and the unmark
                        store.mark_parked(current["_id"])
                    break
                item = _loaded_item(items[0])
                applied = _apply(definition, store, current["_id"], current, item)
                if applied is None:
                    races += 1
                    continue  # another worker changed the instance: read it again, the next tick past the cap
                if not applied:
                    break  # failed, not yet halted: it waits first in the inbox
                after = store.load(current["_id"])
                if after is not None and after.get("halted"):
                    break  # the event that halted stays parked: a retry tries it again, a skip drops it
                store.unpark(current["_id"], item["position"])
                busy = True
    return busy


def next_due(record: dict) -> dt.datetime | None:
    """The earliest armed timer: the store indexes it (`nextDue`), so a tick reads only the
    instances with a due timer. None when nothing is armed."""
    if record.get("retired") or not record.get("timers"):
        return None
    return min(_parse(armed["due"]) for armed in record["timers"].values())


def next_due_text(record: dict) -> str | None:
    due = next_due(record)
    return None if due is None else _iso(due)


def fire_due(definition: Definition, store, now: dt.datetime | None = None, guard=None, pool=None) -> bool:
    """Fire every armed timer that is due; a stale firing does nothing (0006 §7). `guard(key)` is
    the lock the instance's event steps hold, so a firing and an event step never interleave.
    With a `pool`, instances fire side by side. True when an instance had a due timer."""
    now = now or dt.datetime.now(dt.timezone.utc)
    records = [r for r in (store.due(now) if hasattr(store, "due") else store.live())
               if not r.get("halted") and not r.get("parked") and not r["retired"]]
    if pool is None:
        for record in records:
            _fire_guarded(definition, store, record, now, guard)
    else:
        for future in [pool.submit(_fire_guarded, definition, store, r, now, guard) for r in records]:
            future.result()
    return any(_parse(t["due"]) <= now for r in records for t in r["timers"].values())


def _fire_guarded(definition: Definition, store, record: dict, now: dt.datetime, guard) -> None:
    with _guard_for(guard, record["_id"]):
        _fire(definition, store, record, now)


def _fire(definition: Definition, store, record: dict, now: dt.datetime) -> None:
    for name, armed in sorted(record["timers"].items(), key=lambda item: (item[1]["due"], item[0])):
        if _parse(armed["due"]) > now:
            continue
        current = store.load(record["_id"])
        if (current is None or current["retired"] or current.get("halted")
                or current["timers"].get(name, {}).get("armingId") != armed["armingId"]):
            continue
        reaction = definition.reaction(None, name)
        arming, due = armed["armingId"], _parse(armed["due"])

        def run(snapshot: dict, name=name, reaction=reaction, arming=arming, due=due) -> Step:
            fired = {**snapshot["timers"]}
            fired.pop(name, None)
            snapshot = {**snapshot, "timers": fired}
            outcome = step(definition, snapshot, reaction, None, arming, due)
            snapshot = outcome.record
            if snapshot["retired"] and snapshot["retiredAt"] is None:
                snapshot["retiredAt"] = snapshot["position"]
            return Step(snapshot, outcome.commands)

        try:
            done = _guarded(definition, store, current, run, f"timer:{name}:{arming}",
                            {"id": arming, "type": f"timer:{name}"})
        except _Retry as retry:
            store.strike(retry.record)
            return  # the next tick tries the step again
        if not store.commit(done.record, done.commands, CommitGuard("timer", current["position"], name, arming)):
            return  # another lane advanced the instance: this stale view fires nothing more
        if current.get("stepFailures"):
            store.forgive(current["_id"], f"timer:{name}:{arming}")
        record = store.load(record["_id"]) or record
        if record.get("halted"):
            return


# entry id -> monotonic time of its next try: a command kept in the outbox waits with backoff,
# capped at 30 s; its count of real failures (`failures`) is stored with the instance
_WAIT: dict[str, float] = {}
_TRIES: dict[str, int] = {}


def _backoff(failures: int) -> float:
    return min(30.0, 0.5 * 2 ** (failures - 1))


def pending(record: dict) -> bool:
    """Whether an instance has a command to send; none while it is halted."""
    return bool(record["outbox"]) and not record.get("halted")


def dispatch(definition: Definition, store, send, guard=None, clock=time.monotonic, pool=None, transient=None,
             atomic: bool = False) -> bool:
    """Send the commands of every committed step, one instance's strictly in order. `send`
    returns once accepted or rejected and raises when the command must stay in the outbox.
    A failure `transient` names (a lost race, an unreachable store) is retried with backoff until
    it passes and counts nothing; any other counts in the instance's `failures`, and the
    DETERMINISTIC_ATTEMPTS-th halts the instance (0006 §8), whatever restarts happen in between.
    A sent command leaves the outbox by its own write (`store.sent`), so a step that lands while it
    is out keeps what it wrote. With `atomic` the guard (a lock, or key -> lock) is a transaction
    the send joins: the command's events and its leaving the outbox commit together. With a `pool`,
    instances send side by side."""
    records = [r for r in store.with_outbox() if pending(r)]
    run = (definition, store, send, guard, clock, transient, atomic)
    if pool is None:
        return any([_send_all(*run, r) for r in records])
    return any([f.result() for f in [pool.submit(_send_all, *run, r) for r in records]])


def _send_all(definition: Definition, store, send, guard, clock, transient, atomic: bool, record: dict) -> bool:
    sent = False
    for entry in list(record["outbox"]):
        if clock() < _WAIT.get(entry["id"], 0.0):
            break  # this instance waits; its later commands keep their order
        try:
            outcome = _deliver(store, send, guard, record, entry, atomic)
        except BaseException as error:  # whatever a send throws counts here; a stop is the lane's to judge
            if isinstance(error, STOP_SIGNALS):
                raise
            tries = _TRIES[entry["id"]] = _TRIES.get(entry["id"], 0) + 1
            wait = _backoff(tries)
            _WAIT[entry["id"]] = clock() + wait
            if transient is None or not transient(error):
                failures = _strike(definition, store, record, entry, error)
                note = f"failure {failures}/{DETERMINISTIC_ATTEMPTS}"
                if failures >= DETERMINISTIC_ATTEMPTS:
                    _WAIT.pop(entry["id"], None)
                    _TRIES.pop(entry["id"], None)
                    break
            else:
                note = "transient"
            print(f"process manager {definition.name}: {entry['command']} ({entry['id']}) "
                  f"not sent yet, retry in {wait}s ({note}; {error_text(error)})", flush=True)
            break
        _WAIT.pop(entry["id"], None)
        _TRIES.pop(entry["id"], None)
        if outcome is None:
            continue  # it left the outbox before: sent by an earlier round
        if outcome != "accepted":
            print(f"process manager {definition.name}: {entry['command']} ({entry['id']}) "
                  f"rejected: {outcome}", flush=True)
        sent = True
    return sent


def _strike(definition: Definition, store, record: dict, entry: dict, error: BaseException) -> int:
    """Count a real failure of the head command with its own write; the DETERMINISTIC_ATTEMPTS-th
    halts the instance on it, and it and the commands behind it stay in the outbox, in order."""
    reason = f"{entry['command']} ({entry['id']}) not sent: {error_text(error)}"
    failures = store.fail(record["_id"], entry["id"])
    if failures is None:
        return 0  # it left the outbox meanwhile, or the instance halted
    if failures >= DETERMINISTIC_ATTEMPTS:
        halting = {"_id": record["_id"]}
        halt_process(definition.name, halting, reason, failures, command={"id": entry["id"], "type": entry["command"]})
        store.halt(record["_id"], halting["halted"])
    return failures


def _deliver(store, send, guard, record: dict, entry: dict, atomic: bool) -> str | None:
    """Send one command and take it out of the outbox; None when it had left the outbox."""
    if not atomic:
        outcome = send(entry)
        store.sent(record["_id"], entry["id"])  # only the success of the head command clears its count
        return outcome
    with _guard_for(guard, record["_id"]):
        current = store.load(record["_id"])
        if current is None or all(e["id"] != entry["id"] for e in current["outbox"]):
            return None
        outcome = send(entry)
        store.sent(record["_id"], entry["id"])
    return outcome


def retry_instance(store, instance: str) -> dict | None:
    """`ops retry-instance`: the instance runs again; its head command or the step it halted on
    gets fresh attempts, then its inbox is fed. The halt it had; None when it is not halted."""
    record = store.load(instance)
    halted = None if record is None else halted_entry(record)
    if halted is None:
        return None
    store.repair(instance)
    return halted


def skip_instance(store, instance: str, command_id: str) -> dict | None:
    """`ops skip-instance`: pass over what the instance halted on, the outbox command `command_id`
    or the event of that id, then run again. The halt it had; None when it halted on neither."""
    record = store.load(instance)
    halted = None if record is None else halted_entry(record)
    if halted is None:
        return None
    command, event = halted.get("command"), halted.get("event")
    pull = timers = None
    if command is not None and str(command["id"]) == str(command_id):
        pull = str(command["id"])
    elif event is not None and str(event["id"]) == str(command_id):
        timer = str(event.get("type") or "")
        if timer.startswith("timer:"):  # left armed, the same firing would fire and halt again
            name = timer[len("timer:"):]
            if record["timers"].get(name, {}).get("armingId") == str(command_id):
                timers = {k: v for k, v in record["timers"].items() if k != name}
        elif str(command_id).isdigit():
            store.unpark(instance, int(command_id))
    else:
        return None
    store.repair(instance, pull, timers)
    return halted


def halted_instances(definition: Definition, store, limit: int | None = None) -> list[dict]:
    """The `haltedProcesses` entries of 1002 §3 for this process manager, by instance id; at most
    `limit` of them when one is given."""
    out = []
    for record in store.halted(limit):
        halted = halted_entry(record) or {}
        command, event = halted.get("command"), halted.get("event")
        out.append(HaltedProcess(
            f"pm_{definition.name.replace('-', '_')}_1", record["_id"],
            EventRef(str(command["id"]), str(command["type"])) if command else None,
            # halted on an incoming event: the entry names it instead (1002 §3)
            EventRef(str(event["id"]), str(event["type"])) if event and not command else None,
            halted.get("error") or "unknown", int(halted.get("attempts") or 0),
            halted.get("since") or _now()).json())
    return out
