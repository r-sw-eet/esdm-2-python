"""A process manager's halt and repair on the PostgreSQL target, end to end against real stores:
the worker runs as its own process, the event store refuses every fine (a trigger), and the
operator repairs with `ops`. The refusals are counted with a sequence, which no rollback undoes.

Before, the strike count of a failing step and of a failing command lived in the step's
transaction or in the worker's memory: a rollback or a restart forgot it, and three failing
steps of one instance halted the manager's whole subscription. Needs ESDM2PYTHON_TEST_PG and
ESDM2PYTHON_TEST_MONGO (see tests/support.py)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

import support
from esdm2python.adapters.django import DjangoEventSourcingAdapter

pytestmark = support.needs_pg

PM, COLLECTION = "pm_loan_watch_1", "pm_loan_watch"
REFUSE = """
CREATE SEQUENCE IF NOT EXISTS refused_fines;
CREATE OR REPLACE FUNCTION refuse_fines() RETURNS trigger AS $$
BEGIN
    PERFORM nextval('refused_fines');
    RAISE EXCEPTION 'fines are refused here';
END $$ LANGUAGE plpgsql;
CREATE TRIGGER refuse_fines BEFORE INSERT ON eventstore
    FOR EACH ROW WHEN (NEW.type LIKE '%fine-charged') EXECUTE FUNCTION refuse_fines();
"""


class Stack:
    def __init__(self, tmp_path) -> None:
        self.app = support.write(tmp_path, support.files(DjangoEventSourcingAdapter, "library"))
        self.env = {**os.environ, **support.store_env(DjangoEventSourcingAdapter), "WORKER_PROCESSES": "1",
                    "MAILER_BASE_URL": "http://127.0.0.1:9", "PYTHONUNBUFFERED": "1"}
        self.worker: subprocess.Popen | None = None
        self.log = tmp_path / "worker.log"

    def manage(self, *args: str, role: str = "worker") -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "manage.py", *args], cwd=self.app, capture_output=True, text=True,
                              env={**self.env, "APP_ROLE": role}, timeout=120)

    def ops(self, *args: str) -> tuple[int, dict]:
        done = self.manage("ops", *args)
        return done.returncode, json.loads(done.stdout or "null")

    def start(self) -> None:
        self.worker = subprocess.Popen([sys.executable, "manage.py", "worker"], cwd=self.app,
                                       env={**self.env, "APP_ROLE": "worker"}, stdout=self.log.open("a"),
                                       stderr=subprocess.STDOUT)
        # the manager's feed starts at the end of the store: wait until it registered there
        self.wait(lambda: any(s["id"] == PM and s["since"] for s in self.ops("status")[1]["subscriptions"]))

    def stop(self) -> None:
        if self.worker is not None:
            self.worker.terminate()
            self.worker.wait(30)
            self.worker = None

    def run(self, source: str) -> dict:
        done = support.run_driver(self.app, "import json\nfrom shared.runtime import get_app\napp = get_app()\n" + source,
                                  {**self.env, "APP_ROLE": "api"})
        assert done.returncode == 0, done.stderr[-3000:]
        return json.loads(done.stdout.strip().splitlines()[-1])

    def sql(self, statement: str):
        import psycopg

        with psycopg.connect(host=self.env["DB_HOST"], port=self.env["DB_PORT"], dbname=self.env["DB_NAME"],
                             user="app", password="app", autocommit=True) as connection:
            cursor = connection.execute(statement)
            return cursor.fetchall() if cursor.description else None

    def refusals(self) -> int:
        rows = self.sql("SELECT last_value, is_called FROM refused_fines")
        return rows[0][0] if rows[0][1] else 0

    def instance(self, key: str) -> dict | None:
        from pymongo import MongoClient

        return MongoClient(self.env["MONGO_URL"])[self.env["MONGO_DB"]][COLLECTION].find_one({"_id": key})

    def inbox(self, key: str) -> list[int]:
        from pymongo import MongoClient

        rows = MongoClient(self.env["MONGO_URL"])[self.env["MONGO_DB"]][COLLECTION + "_inbox"].find({"instance": key})
        return sorted(row["position"] for row in rows)

    def wait(self, what, timeout: float = 90.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            found = what()
            if found:
                return found
            time.sleep(0.5)
        raise AssertionError(f"timed out; worker log:\n{self.log.read_text()[-4000:]}")


OPEN = """
reader = app.run_register_reader("Jana", "jana@example.org")
late = app.run_open_loan("c-late", reader, "jana@example.org", "Momo", "2026-01-08T17:00:00Z", "2026-01-05T08:00:00Z")
later = app.run_open_loan("c-later", reader, "jana@example.org", "Momo", "2026-01-09T17:00:00Z", "2026-01-06T08:00:00Z")
fine = app.run_open_loan("c-fine", reader, "jana@example.org", "Momo", "2099-03-01T17:00:00Z", "2099-02-26T08:00:00Z")
print(json.dumps({"late": late, "later": later, "fine": fine}))
"""


@pytest.fixture(scope="module")
def halted(tmp_path_factory):
    """Two overdue loans whose fines the store refuses, one loan that runs on; the worker ran
    until both overdue instances halted, then stopped."""
    stack = Stack(tmp_path_factory.mktemp("pmrepair"))
    assert stack.manage("boot", role="api").returncode == 0
    stack.sql(REFUSE)
    stack.start()
    try:
        loans = stack.run(OPEN)
        for key in (loans["late"], loans["later"]):
            stack.wait(lambda key=key: (stack.instance(key) or {}).get("halted"))
        stack.run(f'app.run_return_loan("{loans["late"]}", "2026-01-20")\n'
                  f'app.run_return_loan("{loans["fine"]}", "2026-01-20")\nprint("{{}}")')
        stack.wait(lambda: stack.inbox(loans["late"]))
        # a retired instance may still hold its last command until the next round sends it
        stack.wait(lambda: (stack.instance(loans["fine"]) or {}).get("retired")
                   and not stack.instance(loans["fine"])["outbox"])
    finally:
        stack.stop()
    yield stack, loans
    stack.stop()


def test_three_refused_fines_halt_only_their_instance_on_the_command(halted):
    # catches a count rolled back with the step's transaction or kept in memory (the instance
    # never halts), and a halt of the whole manager for one instance
    stack, loans = halted
    row = stack.instance(loans["late"])
    halt = row["halted"]
    assert halt["command"]["type"] == "charge-fine" and halt["attempts"] == 3 and halt["event"] is None
    assert "fines are refused here" in halt["error"]
    assert stack.refusals() == 6  # three per halted instance, never more
    code, status = stack.ops("status")
    assert code == 1 and status["status"]["processes"] == "HALTED" and status["haltedSubscriptions"] == []
    entries = {e["instance"]: e for e in status["haltedProcesses"]}
    assert set(entries) == {loans["late"], loans["later"]}
    assert entries[loans["late"]]["id"] == PM and entries[loans["late"]]["command"] == {"id": halt["command"]["id"], "type": halt["command"]["type"]}


def test_a_halted_instance_parks_its_later_events_while_others_go_on(halted):
    # catches a halted instance whose later event is passed over, or applied before the halt is repaired
    stack, loans = halted
    assert stack.inbox(loans["late"]) and not stack.instance(loans["late"])["retired"]
    fine = stack.instance(loans["fine"])  # its return went through, under the same manager
    assert fine["retired"] and fine["halted"] is None and fine["outbox"] == []


def test_the_halt_survives_a_restart_without_new_attempts(halted):
    # catches a restart that clears the halt or tries the refused command again
    stack, loans = halted
    before = stack.refusals()
    stack.start()
    try:
        time.sleep(8)
    finally:
        stack.stop()
    assert stack.refusals() == before
    assert stack.instance(loans["late"])["halted"]["attempts"] == 3


def test_retry_instance_sends_the_command_again_and_drains_the_inbox(halted):
    # catches a retry that keeps the halt, skips the command, or leaves the parked return unapplied
    stack, loans = halted
    stack.sql("DROP TRIGGER refuse_fines ON eventstore")
    code, body = stack.ops("retry-instance", PM, loans["late"])
    assert code == 0 and body["inbox"] == 1
    stack.start()
    try:
        stack.wait(lambda: stack.instance(loans["late"])["retired"])
    finally:
        stack.stop()
    row = stack.instance(loans["late"])
    assert row["halted"] is None and row["outbox"] == [] and stack.inbox(loans["late"]) == []
    fines = stack.sql("SELECT count(*) FROM eventstore WHERE type LIKE '%fine-charged'")[0][0]
    assert fines >= 1
    assert stack.ops("retry-instance", PM, loans["late"])[0] == 1  # not halted any more
    assert stack.ops("retry-instance", PM, "no-such-loan")[0] == 2


def test_skip_instance_drops_the_command_it_halted_on(halted):
    # catches a skip that keeps the command, drops another, or leaves the instance halted
    stack, loans = halted
    key = loans["later"]
    command = stack.instance(key)["halted"]["command"]["id"]
    assert stack.ops("skip-instance", PM, key, "not-the-command")[0] == 1
    code, body = stack.ops("skip-instance", PM, key, command)
    assert code == 0 and body["command"]["id"] == command
    row = stack.instance(key)
    assert row["halted"] is None and all(e["id"] != command for e in row["outbox"])
    code, status = stack.ops("status")
    assert code == 0 and status["haltedProcesses"] == []


STEP = r'''
import dataclasses, functools, json
from shared import cursor, store, workers
from shared.mongo import get_db
from shared.runtime import get_app

app = get_app()
definition = workers.PROCESS_MANAGERS[0]


def copy_of(state, event, now=None, today=None):  # a step that fails for one loan only
    if (event or {}).get("copyId") == "c-broken":
        raise TypeError("unsupported operand")
    return (event or {}).get("copyId")


definition = dataclasses.replace(definition, on_event={
    **definition.on_event,
    "loan-opened": dataclasses.replace(definition.on_event["loan-opened"],
                                       set={**definition.on_event["loan-opened"].set, "copyId": copy_of})})
subscription = workers.process_subscription(definition)
cursor.REGISTRY.sleep = lambda seconds: None
reader = app.run_register_reader("Jana", "jana@example.org")
broken = app.run_open_loan("c-broken", reader, "jana@example.org", "Momo", "2099-03-01T17:00:00Z", "2099-02-26T08:00:00Z")
healthy = app.run_open_loan("c-ok", reader, "jana@example.org", "Momo", "2099-03-01T17:00:00Z", "2099-02-26T08:00:00Z")
handled = []
for event in reversed(store.recent(50)):
    if event.type.endswith("loan-opened"):
        handled.append(cursor.REGISTRY.handle_or_halt(subscription.id, event.id, event.type,
                                                      functools.partial(subscription.handle, event)))
rows = get_db()["pm_loan_watch"]
print(json.dumps({"handled": handled, "subscription": cursor.REGISTRY.halted(subscription.id),
                  "broken": rows.find_one({"_id": broken}, {"halted": 1, "parked": 1, "stepFailures": 1, "failingStep": 1, "_id": 0}),
                  "inbox": [r["position"] for r in get_db()["pm_loan_watch_inbox"].find({"instance": broken})],
                  "healthy": rows.find_one({"_id": healthy}, {"halted": 1, "position": 1, "_id": 0})}, default=str))
'''


def test_a_failing_step_halts_its_instance_and_the_manager_goes_on(tmp_path):
    # catches the step's failure count rolled back with the step's transaction: three failing
    # steps of one instance halted the manager's whole subscription
    from support_c import run_app_driver

    found = run_app_driver(tmp_path, DjangoEventSourcingAdapter, STEP)
    assert found["handled"] == [True, True] and found["subscription"] is None
    assert found["broken"]["halted"]["attempts"] == 3 and found["broken"]["stepFailures"] == 3
    event = found["broken"]["halted"]["event"]
    assert event["type"] == "library.loan.loan-opened" and found["broken"]["failingStep"] == "event:" + event["id"]
    assert found["broken"]["parked"] is True
    assert len(found["inbox"]) == 1
    assert found["healthy"]["halted"] is None and found["healthy"]["position"] > 0
