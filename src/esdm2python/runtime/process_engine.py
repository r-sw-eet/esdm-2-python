"""The process engine (proposal 1001 M11): instance documents in MongoDB, one step of an instance
at a time, the timer tick, the sending of the outbox, and the durable halt with its inbox (0006,
1002 section 12). Every lane writes only the fields it owns; a step commits under its guard, so a
second worker on the same instances never applies one twice."""

from __future__ import annotations

import contextlib
import functools
import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Protocol

from pymongo.errors import DuplicateKeyError

from .mongo import get_db
from .process_manager import (
    COMMIT_RACES, HALTED, LIVE, CommitGuard, Definition, Step, commit_update, fresh, key, next_due, on_event, on_timer,
    parse, stored,
)
from .subscriptions import (
    DETERMINISTIC_ATTEMPTS, HALTED_LIST_CAP, OTHER_STORE, REFUSAL, STOPPING, TRANSIENT, EventRef, HaltedProcess,
    Misconfigured, delay, durably, halt_process, now, reading,
)

TICK_MS = 250
# a wait for a due timer ends after this at the latest, and the due time is read again
MAX_WAKE_MS = 3_600_000
# instances that send a command at once, across the process managers of one worker
MAX_DISPATCHES = 8
# instances one read of the tick brings, and at most this many that wait for their turn
TICK_PAGE = 1_000

log = logging.getLogger("process_managers")
_SENDING = ThreadPoolExecutor(max_workers=MAX_DISPATCHES, thread_name_prefix="dispatch")
_SWEEPING = ThreadPoolExecutor(max_workers=16, thread_name_prefix="instances")


class RacesLost(Exception):
    """COMMIT_RACES guard misses in a row: the feed retries the event without counting it."""

    transient = True


class Refused(Exception):
    """A repair that changes nothing, with the code `ops` answers."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Lanes:
    """One task at a time per instance; a lane exists while somebody holds it or waits for it."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, tuple[threading.Lock, int]] = {}

    @contextlib.contextmanager
    def lane(self, instance: str, wait: bool = True) -> Iterator[bool]:
        """Yields False at once when the lane is busy and `wait` is false."""
        with self._guard:
            lock, users = self._locks.get(instance, (threading.Lock(), 0))
            self._locks[instance] = (lock, users + 1)
        held = lock.acquire(blocking=wait)
        try:
            yield held
        finally:
            if held:
                lock.release()
            with self._guard:
                lock, users = self._locks.pop(instance)
                if users > 1:
                    self._locks[instance] = (lock, users - 1)


class Stopped(Exception):
    """The worker stops before the event is tried again: the next one handles it."""

    transient = True


class Feed(Protocol):
    """How far the feed of a process manager is, and how far it has to come."""

    def newest(self) -> int | None:
        """The position the feed reaches with what is stored now; None when that is nothing."""

    def reached(self) -> int | None:
        """This process has handled the feed up to here."""

    def running(self) -> bool:
        """The feed is neither halted nor retrying."""


def collection_name(manager: str) -> str:
    return "pm_" + manager.replace("-", "_")


def halt_of(row: dict) -> dict | None:
    """The stored halt. An older release kept `true` or the error text: it halted on its head
    command after the failures that takes."""
    halted = row.get("halted")
    if halted is None or halted is False or isinstance(halted, dict):
        return halted or None
    head = next(iter(row.get("outbox") or []), None)
    return {"error": halted if isinstance(halted, str) else "unknown", "event": None, "since": now(),
            "command": None if head is None else {"id": head["id"], "type": head["command"]},
            "attempts": DETERMINISTIC_ATTEMPTS}


# a halted instance fires nothing, and one with an inbox fires after it
_FIRES = {"halted": LIVE, "parked": {"$ne": True}}
# what only an instance of v0.2 and before holds
_BEFORE = ("manager", "pending", "next_due", "key", "outbox.strikes")


def _carried(definition: Definition, row: dict) -> dict:
    record = stored(definition, {"_id": str(row.get("_id") or row.get("key")), **row}) or {}
    kept = {name: record[name] for name in fresh(definition, "")}
    kept["outbox"] = [{"id": entry["id"], "command": entry["command"], "type": entry.get("type") or entry["command"],
                       "data": entry.get("data") or {}} for entry in record["outbox"]]
    strikes = record["outbox"][0].get("strikes") if record["outbox"] else None
    return kept | {"nextDue": next_due(kept["timers"])} | ({"failures": int(strikes)} if strikes else {}) | (
        {"parked": True} if record.get("parked") else {})


class ProcessManager:
    """One process manager with its instances and their inbox. `send` gives a command to the write
    side and raises whatever that raises."""

    def __init__(self, definition: Definition, send: Callable[[dict], None]) -> None:
        self.definition = definition
        self.send = send
        self.id = collection_name(definition.name) + "_1"
        self._lanes = Lanes()
        self._guard = threading.Lock()
        self._dispatching: dict[str, bool] = {}  # instance -> asked for again while its commands go out
        self._sweeping: set[tuple[str, str]] = set()
        self._resting: dict[str, float] = {}  # instance -> when its failed step is tried again
        self._pauses: dict[str, tuple[int, float]] = {}  # command id -> tries so far, not before
        self._settled = False
        self._mark: tuple[str, int | None] | None = None  # when due timers were seen, and the newest event then
        self._mark_pause = (0, 0.0)  # tries so far, not before
        self._woken = threading.Event()  # by every commit: it can bring the earliest due time forward

    @property
    def instances(self):
        return get_db()[collection_name(self.definition.name)]

    @property
    def inbox(self):
        return get_db()[collection_name(self.definition.name) + "_inbox"]

    # --- the feed: one event at a time, applied or parked behind a halt

    def key(self, event: dict) -> str | None:
        return key(self.definition, event)

    def handle(self, event: dict) -> None:
        """The handle of the subscription `pm_<name>_1`."""
        instance = self.key(event)
        if instance is None:
            return
        with self._lanes.lane(instance):
            outline = self._outline(instance)
            if outline is not None and (outline["halted"] or outline["parked"]):
                self.park(instance, event)
                return
            owes = self._apply(instance, event)
            while owes is None:
                if STOPPING.wait(max(0.0, self._resting.get(instance, 0.0) - time.monotonic())):
                    raise Stopped(f"the worker stops before event {event['id']} is tried again")
                owes = self._apply(instance, event)
        if owes:
            self.dispatch_later(instance)

    def _load(self, instance: str) -> dict | None:
        return stored(self.definition, self.instances.find_one({"_id": instance}))

    def _outline(self, instance: str) -> dict | None:
        """What the lanes ask of a record before a step; it reads a record no step can use."""
        row = self.instances.find_one({"_id": instance}, {"halted": 1, "parked": 1, "outbox.id": 1})
        if row is None:
            return None
        return {"halted": row.get("halted") not in (None, False), "parked": row.get("parked") is True,
                "owes": bool(row.get("outbox"))}

    def _halted(self, instance: str) -> bool:
        outline = self._outline(instance)
        return outline is not None and outline["halted"]

    def commit(self, step: Step, guard: CommitGuard) -> bool:
        """False on a guard miss: somebody else advanced the instance first."""
        for warning in step.warnings:
            log.warning("%s: %s", self.definition.name, warning)
        where, update, upsert = commit_update(step, guard)
        try:
            result = self.instances.update_one(where, update, upsert=upsert)
        except DuplicateKeyError:  # the upsert met the record its guard did not match
            return False
        if result.matched_count == 0 and result.upserted_id is None:
            return False
        self._woken.set()
        return True

    def _apply(self, instance: str, event: dict) -> bool | None:
        """Apply one event; a failure not known to be transient counts, the third halts the instance.
        True when the instance has commands to send, None when the event is to be tried again later."""
        step_id = "event:" + event["id"]
        races = 0
        while True:
            if self._halted(instance):  # since the caller looked: the event waits like every later one
                self.park(instance, event)
                return False
            try:
                record = self._load(instance)
                step = on_event(self.definition, record, event)
                applied = step is None or self.commit(step, CommitGuard("event", event["position"]))
            except BaseException as error:
                failures = self._failed(instance, step_id, {"id": event["id"], "type": event["type"]}, error, event)
                if failures is None:
                    return False
                self._resting[instance] = time.monotonic() + delay(failures)
                return None
            self._resting.pop(instance, None)
            if not applied:
                races += 1
                if races >= COMMIT_RACES:
                    raise RacesLost(f"instance {instance} lost {COMMIT_RACES} commit races in a row on {event['id']}")
                continue
            if record is not None and record.get("failingStep") == step_id:
                self._forgive(instance, step_id)
            return step is not None and bool(step.record["outbox"])

    # --- failures: counted on the instance, apart from the step that failed

    def _failed(self, instance: str, step: str, event_ref: dict | None, error: BaseException,
                event: dict | None = None) -> int | None:
        """A failure of a step, its read and its commit included: a transient one is the caller's to
        try again, any other counts. None once the instance halted. When the store refuses the
        count too, the failure leaves the instance."""
        kind, text = reading(error)
        if kind == TRANSIENT:
            raise error
        try:
            failures = self._strike_step(instance, step)
            if failures < DETERMINISTIC_ATTEMPTS:
                log.warning("%s: instance %s failed on %s (%s)", self.definition.name, instance, step, text)
                return failures
            if event is not None:
                self.park(instance, event)
            self._halt(instance, {"error": text, "command": None, "event": event_ref, "attempts": failures})
            return None
        except Exception as unrecorded:
            raise unrecorded if reading(unrecorded)[0] == TRANSIENT else error

    def _strike(self, instance: str, fields: dict) -> None:
        """A failure on the first event creates the record."""
        insert = fresh(self.definition, instance)
        del insert["_id"]
        durably(lambda: self.instances.update_one({"_id": instance}, {"$set": fields, "$setOnInsert": insert},
                                                  upsert=True), refused="throw")

    def _strike_step(self, instance: str, step: str) -> int:
        """The count belongs to one step: another one starts again at one."""
        row = self.instances.find_one({"_id": instance}, {"failingStep": 1, "stepFailures": 1}) or {}
        failures = int(row.get("stepFailures") or 0) + 1 if row.get("failingStep") == step else 1
        self._strike(instance, {"stepFailures": failures, "failingStep": step})
        return failures

    def _forgive(self, instance: str, step: str) -> None:
        self.instances.update_one({"_id": instance, "failingStep": step},
                                  {"$unset": {"stepFailures": "", "failingStep": ""}})

    def _halt(self, instance: str, halt: dict) -> None:
        log.critical("%s: instance %s halted: %s; after a fix run `ops retry-instance %s %s`", self.definition.name,
                     instance, halt["error"], self.id, instance)
        halt_process(self.instances, fresh(self.definition, instance), halt)

    # --- the outbox: after the commit, one instance's commands in their order

    def _waits(self, command_id: str) -> bool:
        return self._pauses.get(command_id, (0, 0.0))[1] > time.monotonic()

    def dispatch_later(self, instance: str) -> None:
        """One dispatch per instance is enough: a wish while it runs is kept for its end."""
        if STOPPING.is_set():
            return
        with self._guard:
            if instance in self._dispatching:
                self._dispatching[instance] = True
                return
            self._dispatching[instance] = False
        _SENDING.submit(self._dispatch_queued, instance)

    def _dispatch_queued(self, instance: str) -> None:
        with self._guard:
            self._dispatching[instance] = False
        try:
            with self._lanes.lane(instance):
                self.dispatch(instance)
        except BaseException as error:
            log.error("%s: dispatch of %s failed (%s)", self.definition.name, instance, reading(error)[1])
        with self._guard:
            again = self._dispatching.pop(instance)
        if again:
            self.dispatch_later(instance)

    def dispatch(self, instance: str) -> None:
        """A command that has to wait holds back the ones behind it."""
        record = self._load(instance)
        if record is None or record["halted"] is not None:
            return
        failures = int(record.get("failures") or 0)
        for entry in record["outbox"]:
            if STOPPING.is_set() or self._waits(entry["id"]):
                return
            kind, text = self._sent(entry)
            if kind is not None and kind != REFUSAL:
                tries = self._pauses.get(entry["id"], (0, 0.0))[0] + 1
                self._pauses[entry["id"]] = (tries, time.monotonic() + delay(tries))
                if kind != TRANSIENT:
                    failures += 1
                    self._strike(instance, {"failures": failures})
                    if failures >= DETERMINISTIC_ATTEMPTS:
                        self._pauses.pop(entry["id"], None)
                        command = {"id": entry["id"], "type": entry["command"]}
                        self._halt(instance, {"error": f"{entry['command']} ({entry['id']}) not sent: {text}",
                                                     "command": command, "event": None, "attempts": failures})
                        return
                log.warning("%s: %s will be sent again in %.1fs (%s)", self.definition.name, entry["id"], delay(tries),
                            text)
                return
            if kind == REFUSAL:  # the answer to the command, so the reaction is done
                log.warning("%s: %s rejected: %s", self.definition.name, entry["id"], text)
            self._pauses.pop(entry["id"], None)
            failures = 0
            self.instances.update_one({"_id": instance},
                                      {"$pull": {"outbox": {"id": entry["id"]}}, "$unset": {"failures": ""}})

    def _sent(self, entry: dict) -> tuple[str | None, str]:
        try:
            self.send(entry)
            return None, ""
        except BaseException as error:
            return reading(error)

    # --- the inbox: the events that came while the instance was halted

    def park(self, instance: str, event: dict) -> None:
        """Stored in feed order; the instance is marked until its inbox drains, so a feed event needs
        no second read to know that it must wait too."""
        self.inbox.update_one({"_id": f"{instance}:{event['id']}"},
                              {"$setOnInsert": {"instance": instance, "position": event["position"], "event": event}},
                              upsert=True)
        self.instances.update_one({"_id": instance}, {"$set": {"parked": True}})

    def _unpark(self, instance: str) -> None:
        """An empty inbox unmarks the instance; an event another worker parked meanwhile marks it again."""
        self.instances.update_one({"_id": instance}, {"$unset": {"parked": ""}})
        if self.inbox.count_documents({"instance": instance}, limit=1):
            self.instances.update_one({"_id": instance}, {"$set": {"parked": True}})

    def drain(self, instance: str) -> None:
        """After a repair: the outbox goes out first, then the parked events in feed order."""
        outline = self._outline(instance)
        if outline is None or outline["halted"] or outline["owes"]:
            return
        parked = list(self.inbox.find({"instance": instance}).sort("position", 1).limit(100))
        if not parked:
            self._unpark(instance)
            return
        for entry in parked:
            if STOPPING.is_set():
                return
            owes = self._apply(instance, entry["event"])
            if owes is None or self._halted(instance):  # the event that halted stays: a retry tries it again, a skip drops it
                return
            self.inbox.delete_one({"_id": entry["_id"]})
            if owes:
                self.dispatch_later(instance)
                return

    # --- timers

    def fire_due(self, instance: str, at: str) -> None:
        """Every due timer of one instance, read in its lane, so no feed step is overtaken."""
        try:
            record = self._load(instance)
            if record is None or record["halted"] is not None or record.get("parked") is True:
                return
            due = sorted((timer["due"], name, timer["armingId"]) for name, timer in record["timers"].items()
                         if timer["due"] <= at)
        except BaseException as error:
            self._failed(instance, "timers", None, error)
            return
        position, owes = record["position"], False
        for _, name, armed in due:
            if STOPPING.is_set():
                break
            step_id = f"timer:{name}:{armed}"
            try:
                step = on_timer(self.definition, record, name, armed)
                if step is not None and not self.commit(step, CommitGuard("timer", position, name, armed)):
                    return  # this stale view must fire nothing more
            except BaseException as error:
                self._failed(instance, step_id, {"id": armed, "type": f"timer:{name}"}, error)
                return
            if record.get("failingStep") == step_id:
                self._forgive(instance, step_id)
            if step is not None:
                record, owes = step.record, owes or bool(step.record["outbox"])
        if owes:
            self.dispatch_later(instance)

    def _sweep(self, what: str, instance: str, task: Callable[[], None]) -> None:
        """One instance that fails or is busy holds up no other one: the next tick comes to it again."""
        with self._guard:
            if STOPPING.is_set() or (what, instance) in self._sweeping:
                return
            self._sweeping.add((what, instance))
        _SWEEPING.submit(self._swept, what, instance, task)

    def _swept(self, what: str, instance: str, task: Callable[[], None]) -> None:
        try:
            with self._lanes.lane(instance, wait=False) as held:
                if held:
                    task()
        except BaseException as error:
            log.error("%s: %s of %s failed (%s)", self.definition.name, what, instance, reading(error)[1])
        finally:
            with self._guard:
                self._sweeping.discard((what, instance))

    def may_fire_until(self, feed: Feed) -> str | None:
        """Timers due by the time this answers may fire: every event stored by then is applied, one that
        cancels them included. The mark stays until the feed has passed it: one that moved on with the
        newest event would never be reached under steady traffic."""
        if not feed.running():
            return None
        if self._mark is None:
            at, (tries, not_before) = now(), self._mark_pause
            if not_before > time.monotonic():
                return None
            if self.instances.find_one({**_FIRES, "nextDue": {"$ne": None, "$lte": at}}, {"_id": 1}) is None:
                return None
            try:
                before, newest = feed.reached(), feed.newest()
                if before is not None and before > (-1 if newest is None else newest):
                    raise Misconfigured(f"{OTHER_STORE}: the feed is at {before}, and the newest event is {newest}")
                self._mark = (at, newest)
            except Exception as error:
                self._mark_pause = (tries + 1, time.monotonic() + delay(tries + 1))
                log.warning("%s: due timers wait, the newest event was not read (%s)", self.definition.name,
                            reading(error)[1])
                return None
            self._mark_pause = (0, 0.0)
        at, newest = self._mark
        reached = feed.reached()
        if newest is not None and (reached is None or reached < newest):
            return None
        self._mark = None
        return at

    def _due_by(self, at: str) -> Iterable[dict]:
        return self.instances.find({**_FIRES, "nextDue": {"$ne": None, "$lte": at}}, {"_id": 1}, batch_size=TICK_PAGE)

    def tick(self, feed: Feed) -> None:
        """Fires due timers, sends the outbox and drains repaired inboxes."""
        if not self._settled:
            self._settle_next_due()
            self._settled = True
        at = self.may_fire_until(feed)
        if at is not None:
            for row in self._due_by(at):
                if len(self._sweeping) >= TICK_PAGE:
                    break
                self._sweep("timers", row["_id"], functools.partial(self.fire_due, row["_id"], at))
        owing = self.instances.find({"outbox.0": {"$exists": True}, "halted": LIVE}, {"outbox.id": 1},
                                    batch_size=TICK_PAGE)
        for row in owing:
            if len(self._dispatching) >= TICK_PAGE:
                break
            # those that wait for their pause are passed over, so they hide nobody
            if row["_id"] not in self._dispatching and not self._waits(row["outbox"][0]["id"]):
                self.dispatch_later(row["_id"])
        for row in self.instances.find({"parked": True, "halted": LIVE}, {"_id": 1}, batch_size=TICK_PAGE):
            if len(self._sweeping) >= TICK_PAGE:
                break
            if self._resting.get(row["_id"], 0.0) <= time.monotonic():
                self._sweep("inbox", row["_id"], functools.partial(self.drain, row["_id"]))

    def run(self, feed: Feed) -> None:
        """Until the worker stops: a tick every TICK_MS, and one at the earliest due timer."""
        while not STOPPING.is_set():
            started, ran_at = time.monotonic(), now()
            self._woken.clear()
            try:
                self.tick(feed)
            except Exception as error:
                log.error("%s: the tick failed (%s)", self.definition.name, reading(error)[1])
            while (wait := self._until_next_tick(started, ran_at)) > 0 and self._woken.wait(wait):
                self._woken.clear()
                if STOPPING.is_set():
                    return

    def stop(self, deadline: float) -> None:
        """With STOPPING set: waits for the steps and sends that run, up to the deadline."""
        self._woken.set()
        while (self._sweeping or self._dispatching) and time.monotonic() < deadline:
            time.sleep(0.02)

    def _until_next_tick(self, started: float, ran_at: str) -> float:
        """In seconds. A timer the last tick already saw due waits for the poll, so one that keeps
        failing never spins."""
        wait = started + TICK_MS / 1000 - time.monotonic()
        try:
            due = self.earliest_due()
        except Exception as error:
            log.warning("%s: the next timer was not read (%s)", self.definition.name, reading(error)[1])
            due = None
        if due is not None and due > ran_at:
            wait = min(wait, MAX_WAKE_MS / 1000, parse(due).timestamp() - time.time())
        return max(0.0, wait)

    def earliest_due(self) -> str | None:
        """Of a live instance: a halted one fires nothing, so its timer must not wake the engine."""
        row = self.instances.find_one({**_FIRES, "nextDue": {"$ne": None}}, {"nextDue": 1}, sort=[("nextDue", 1)])
        return None if row is None else row["nextDue"]

    def _settle_next_due(self) -> None:
        """Records of an older release hold timers but no nextDue, which the tick selects on."""
        for row in self.instances.find({"nextDue": {"$exists": False}}):
            try:
                due = next_due((stored(self.definition, row) or {})["timers"])
            except Exception:  # the tick takes it up at once and counts the failure on this instance
                due = now()
            self.instances.update_one({"_id": row["_id"], "nextDue": {"$exists": False}}, {"$set": {"nextDue": due}})

    def carry_over(self) -> None:
        """Instances of v0.2 and before: in one collection for all managers, the counts in other fields."""
        before = get_db()["pm_instances"]
        for row in before.find({"manager": self.definition.name}):
            with contextlib.suppress(DuplicateKeyError):
                self.instances.insert_one(_carried(self.definition, row["record"]))
            before.delete_one({"_id": row["_id"]})
        for row in self.instances.find({"$or": [{name: {"$exists": True}} for name in _BEFORE]}):
            self.instances.replace_one({"_id": row["_id"]}, _carried(self.definition, row))

    def ensure_indexes(self) -> None:
        self.instances.create_index([("nextDue", 1)])
        self.instances.create_index([("halted", 1)], partialFilterExpression={"outbox.0": {"$exists": True}},
                                    name="halted_with_outbox")
        self.instances.create_index([("parked", 1)], partialFilterExpression={"parked": True}, name="parked_true")
        self.inbox.create_index([("instance", 1), ("position", 1)])

    # --- what `ops` and /health ask

    def halted_instances(self, cap: int | None = HALTED_LIST_CAP) -> list[dict]:
        """The `haltedProcesses` entries of 1002 section 3, by instance id; `cap` None lists every one."""
        found = self.instances.find({"halted": HALTED}, {"halted": 1, "outbox": {"$slice": 1}}).sort("_id", 1)
        entries = []
        for row in found if cap is None else found.limit(cap):
            halt = halt_of(row) or {}
            command, event = halt.get("command"), halt.get("event")
            entries.append(HaltedProcess(
                self.id, row["_id"], EventRef(**command) if command else None, EventRef(**event) if event else None,
                halt.get("error") or "unknown", int(halt.get("attempts") or 0), halt.get("since") or now()).json())
        return entries

    def _repairable(self, instance: str) -> tuple[dict, dict]:
        row = self.instances.find_one({"_id": instance})
        if row is None:
            raise Refused("UNKNOWN_INSTANCE", f"{self.id} has no instance {instance}")
        halt = halt_of(row)
        if halt is None:
            raise Refused("NOT_HALTED", f"instance {instance} of {self.id} is not halted")
        return row, halt

    def _repair(self, instance: str, fields: dict, unset: tuple = (), pull: dict | None = None) -> None:
        cleared = {name: "" for name in ("failures", "stepFailures", "failingStep", *unset)}
        done = self.instances.update_one({"_id": instance, "halted": HALTED},
                                         {"$set": {"halted": None, **fields}, "$unset": cleared, **({"$pull": pull} if pull else {})})
        if done.matched_count != 1:
            raise Refused("NOT_HALTED", f"instance {instance} of {self.id} is not halted")

    def retry_instance(self, instance: str) -> dict:
        """The head command or the halted event is tried again, then the inbox drains."""
        _, halt = self._repairable(instance)
        self._repair(instance, {})
        return {**halt, "inbox": self.inbox.count_documents({"instance": instance})}

    def skip_instance(self, instance: str, halted_id: str) -> dict:
        """Drops the halted command, or passes over the halted event or timer, then the inbox drains."""
        row, halt = self._repairable(instance)
        command, event = halt.get("command"), halt.get("event")
        if command is not None and command["id"] == halted_id:
            self._repair(instance, {}, pull={"outbox": {"id": halted_id}})
        elif event is not None and event["id"] == halted_id:
            name = event["type"].removeprefix("timer:")
            timers = dict(row.get("timers") or {})
            # left armed, the same firing would halt the instance again; a newer arming stays
            if event["type"].startswith("timer:") and timers.get(name, {}).get("armingId") == halted_id:
                del timers[name]
                self._repair(instance, {"nextDue": next_due(timers)}, unset=(f"timers.{name}",))
            else:
                self.inbox.delete_one({"_id": f"{instance}:{halted_id}"})
                self._repair(instance, {})
        else:
            on = (command or event or {}).get("id")
            raise Refused("WRONG_EVENT", f"instance {instance} of {self.id} is halted on {on}, not on {halted_id}")
        log.critical("%s: instance %s skips %s by ops skip-instance", self.definition.name, instance, halted_id)
        return {**halt, "inbox": self.inbox.count_documents({"instance": instance})}
