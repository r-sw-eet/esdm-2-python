"""A boundary write (0007) on the PostgreSQL target, against a real database: the narrowed read
under the append lock still sees every consulted event, so the invariants hold, and it reads
only the instance's rows. Needs ESDM2PYTHON_TEST_PG and ESDM2PYTHON_TEST_MONGO."""

from __future__ import annotations

import json

import pytest

from esdm2python.adapters.django import DjangoEventSourcingAdapter
from support import files, needs_pg, run_driver, store_env, write

pytestmark = needs_pg

DRIVER = r'''
import json
from django.core.management import call_command
call_command("boot")
from shared import store
from shared.errors import InvariantViolation
from shared.runtime import get_app

seen = []
real = store._consulted
def counting(connection, consults):
    rows = real(connection, consults)
    seen.append([kind for kind, _ in rows])
    return rows
store._consulted = counting

app = get_app()
for i in range(30):
    app.run_register_reader(f"R{i}", f"r{i}@example.org")
refused = []
for email in ("r3@example.org", "r3@example.org", "new@example.org"):
    try:
        app.run_register_reader("Twin", email)
        refused.append(False)
    except InvariantViolation:
        refused.append(True)
reader = app.run_register_reader("Closer", "close@example.org")
app.run_close_account(reader)
try:
    app.run_register_reader("Again", "close@example.org")
    reopened = True
except InvariantViolation:
    reopened = False
print(json.dumps({"refused": refused, "reopened": reopened, "seen": seen}))
'''


@pytest.fixture(scope="module")
def result(tmp_path_factory) -> dict:
    app = write(tmp_path_factory.mktemp("boundary"), files(DjangoEventSourcingAdapter, "library"))
    done = run_driver(app, DRIVER, {**store_env(DjangoEventSourcingAdapter), "APP_ROLE": "api"})
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_narrowed_read_keeps_every_invariant(result):
    # catches a narrowing that hides a consulted event: a second card for one e-mail, or a
    # closed account that still blocks a new registration
    assert result["refused"] == [True, True, False]
    assert result["reopened"] is True


def test_the_check_reads_only_the_instances_rows(result):
    # catches a check that reads every reader-registered event, not the one e-mail's
    twin = result["seen"][30]  # the first twin of r3, after 30 registrations
    assert twin == ["library.reader.reader-registered"]
    assert result["seen"][-1] == ["library.reader.reader-registered", "library.reader.account-closed"]
