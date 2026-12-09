"""The process engine under faults that a seed draws (blueprint/vectors/README.md, "The fault tests")."""

from __future__ import annotations

import json

import pytest
from family_app import FULL, VECTORS
from fault_schedule import PURE_RUN, feed_event, schedule
from live import App, both, live_app
from stores import seeds

SUITE = json.loads((VECTORS / "pm-schedule.json").read_text())
full = pytest.mark.skipif(not FULL, reason="full tier")

RUN = PURE_RUN + """
from shared.process_engine import ProcessManager
from shared.process_manager import iso
import datetime
definition = next(d for d in DEFINITIONS if d.name == "loan-watch")
clock = lambda: iso(datetime.datetime.now(datetime.timezone.utc))
pm = LoanWatch()

class Gone(BaseException):
    '''What every call of an ended worker meets.'''

class Watched:
    '''A collection as one engine sees it; the engine ends before the write its fault names.'''
    def __init__(self, engine, real):
        self.engine, self.real = engine, real
    def __getattr__(self, op):
        found = getattr(self.real, op)
        if not callable(found):
            return found
        def call(*args, **kwargs):
            self.engine.alive(op in WRITES)
            return found(*args, **kwargs)
        return call

class Engine(ProcessManager):
    '''A worker of its own on the shared read store.'''
    def __init__(self):
        super().__init__(definition, self.receive)
        self.dead, self.writes, self.dies, self.lock = False, 0, None, threading.Lock()
    def alive(self, write=False):
        with self.lock:
            if write and self.dies is not None:
                self.dead = self.dead or self.writes >= self.dies
                self.writes += 1
            if self.dead:
                raise Gone()
    @property
    def instances(self):
        return Watched(self, pm.rows)
    @property
    def inbox(self):
        return Watched(self, pm.inbox)
    def receive(self, entry):
        self.alive()
        receiver.take(entry)
    def give(self, event):
        with contextlib.suppress(Gone):
            self.handle(event)
    def swept(self):
        with contextlib.suppress(Gone):
            self.tick(pm.feed)

class Receiver:
    '''The first receipt of an id takes effect, a later one answers the same.'''
    def __init__(self):
        self.effects, self.sends, self.skipped = {}, {}, []
        self.failing, self.failed, self.lock = None, 0, threading.Lock()
    def take(self, entry):
        with self.lock:
            one = entry["id"]
            self.sends.setdefault(one, []).append(json.dumps([entry["type"], entry["data"]], sort_keys=True))
            if one in self.effects:
                return
            if self.failing == "halt":
                self.failed += 1
                raise RuntimeError("the receiver is broken")
            if self.failing == "lost-send":
                self.failing = None
                raise lost_read_store()
            self.effects[one] = {"type": entry["type"], "data": entry["data"]}
            if self.failing == "lost-answer":
                self.failing = None
                raise lost_read_store()

receiver = current = None
def waits(one):
    doc = pm.doc(one)
    if doc is None or doc.get("halted"):
        return False
    return (bool(doc["outbox"]) or doc.get("parked") is True or pm.inbox.count_documents({"instance": one}) > 0
            or any(t["due"] <= clock() for t in doc["timers"].values()))
def idle(engine, one):
    end = time.monotonic() + 20
    while not engine.dead and waits(one):
        assert time.monotonic() < end, f"{one} is never idle: {pm.doc(one)}"
        engine.swept()
        wait(2)
        advance(31_000)  # past the pause before a command is sent again
def whole(engine, event, one):
    engine.give(event)
    idle(engine, one)

def run_none(engine, event, one, step, steps):
    whole(engine, event, one)
def run_again(engine, event, one, step, steps):
    engine.give(event)
    whole(engine, event, one)
def run_older(engine, event, one, step, steps):
    at = step["at"] // 2 - 1
    if at >= 0:
        before, older = steps[at]
        engine.give(older)
        idle(engine, before["instance"])
    whole(engine, event, one)
def run_rival(engine, event, one, step, steps):
    rival = Engine()
    for failed in together(lambda: whole(engine, event, one), lambda: whole(rival, event, one)):
        assert failed is None, repr(failed)
def run_kill(engine, event, one, step, steps):
    nonlocal current
    engine.writes, engine.dies = 0, step["after"]
    whole(engine, event, one)
    engine.dies = None
    if engine.dead:
        counts["kill"] += 1
        current = Engine()
        whole(current, event, one)
def run_lost(engine, event, one, step, steps):
    receiver.failing = step["fault"]
    whole(engine, event, one)
    counts[step["fault"]] += receiver.failing is None
    receiver.failing = None
def run_halt(engine, event, one, step, steps):
    receiver.failing, receiver.failed = "halt", 0
    whole(engine, event, one)
    receiver.failing = None
    halted = (pm.doc(one) or {}).get("halted")
    if not halted:
        return
    assert (receiver.failed, halted["attempts"]) == (3, 3), f"halted after {receiver.failed}"
    counts["halt"] += 1
    engine.give(event)
    engine.swept()
    wait(5)
    assert pm.doc(one)["halted"] == halted, "the halt changed"
    command = halted["command"]["id"]
    if input["ops"]:
        args = ["retry-instance", engine.id, one] if step["repair"] == "retry" else ["skip-instance", engine.id, one, command]
        done = ops(*args)
        assert done.code == 0, [args, done.answer, done.stderr]
    elif step["repair"] == "retry":
        engine.retry_instance(one)
    else:
        engine.skip_instance(one, command)
    if step["repair"] == "skip":
        receiver.skipped.append(command)
    idle(engine, one)
FAULTS = {"none": run_none, "again": run_again, "older": run_older, "rival": run_rival, "kill": run_kill, "lost-send": run_lost,
          "lost-answer": run_lost, "halt": run_halt}

def told(sent, skipped, records):
    '''Arming ids, also those in the ids of commands, by their order of appearance.'''
    seen = []
    def place(one):
        if one not in seen:
            seen.append(one)
        return f"arming {seen.index(one)}"
    def command(one):
        manager, instance, trigger, n = one.split(":")
        return ":".join([manager, instance, trigger if trigger.isdigit() else place(trigger), n])
    names = ("_id", "state", "position", "retired", "retiredAt", "timers", "nextDue", "outbox", "halted")
    return {"sent": [{"id": command(c["id"]), "type": c["type"], "data": c["data"]} for c in sent], "skipped": [command(one) for one in skipped],
            "records": [{n: {t: {**r[n][t], "armingId": place(r[n][t]["armingId"])} for t in sorted(r[n])} if n == "timers" else r.get(n) for n in names}
                        for r in records]}

problems, counts = [], {"kill": 0, "lost-send": 0, "lost-answer": 0, "halt": 0}
for one in input["runs"]:
    pm.rows.delete_many({})
    pm.inbox.delete_many({})
    receiver, current, steps = Receiver(), Engine(), one["steps"]
    tell = lambda text, got: problems.append(f"seed {one['seed']} {text}: {got}")
    try:
        for step, event in steps:
            before = (pm.doc(step["instance"]) or {"position": -1})["position"]
            FAULTS[step["fault"]](current, event, step["instance"], step, steps)
            after = pm.doc(step["instance"]) or {"position": -1}
            if after["position"] < before:
                tell(f"step {step['at']} went back", [before, after])
            if after.get("halted"):
                tell(f"step {step['at']} is halted", after["halted"])
    except Exception as error:
        tell("stopped", repr(error))
        continue
    want = one["expect"] or pure_run(definition, steps, clock())
    got = told([{"id": i, **e} for i, e in receiver.effects.items()], receiver.skipped, list(pm.rows.find().sort("_id", 1)))
    wanted = told(want["sent"], want["skipped"], want["records"])
    for part in got:
        if got[part] != wanted[part]:
            tell(part, {"got": got[part], "wanted": wanted[part]})
    for command, every in receiver.sends.items():
        if len(set(every)) != 1:
            tell("sends of " + command, every)
        if command not in receiver.effects and command not in receiver.skipped:
            tell("sent without effect", command)
return {"problems": problems[:10], "counts": counts}
"""


def faults(app: App, drawn: list[int], ops: bool, expected: bool) -> None:
    expect = {case["input"]["seed"]: case["expect"]["value"] for case in SUITE["cases"]} if expected else {}
    runs = [{"seed": seed, "expect": expect.get(seed),
             "steps": [[step, feed_event(SUITE["data"]["events"], step["event"], step["instance"], step["at"])] for step in schedule(seed)]} for seed in drawn]
    got = app.ask(RUN, {"runs": runs, "ops": ops})
    assert got["problems"] == []
    assert len(drawn) == 1 or all(got["counts"].values()), f"a fault never struck: {got['counts']}"


# blueprint-test: P0006-5.faults-of-a-seed-change-nothing
@both
def test_the_faults_of_a_seed_change_nothing(target):
    with live_app(target, events=False) as app:
        faults(app, seeds(20), ops=True, expected=True)


# blueprint-test: P0006-5.faults-of-many-seeds-change-nothing
@full
@both
def test_the_faults_of_200_seeds_change_nothing(target):
    with live_app(target, events=False) as app:
        drawn = seeds(200)
        for at in range(0, len(drawn), 25):
            faults(app, drawn[at:at + 25], ops=False, expected=False)
