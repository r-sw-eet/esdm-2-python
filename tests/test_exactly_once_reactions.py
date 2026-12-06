"""A reaction handled again has no second effect: a policy's event delivered twice (a crash
before its cursor moved) and a process manager's command sent twice (a crash before its outbox
was written). A create mints the identity derived from the reaction, so the second one finds
its subject taken by itself; a mutate finds its own event on the subject by the cause it wrote.
An outbound call carries its reaction as the Idempotency-Key, so a call made again after a crash
is seen once by the other system. Each test names the wrong implementation it catches. The
store parts need ESDM2PYTHON_TEST_PG / _ESDB and _MONGO (see tests/support.py)."""

from __future__ import annotations

import threading
import types
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import support
from esdm2python.adapters.django import DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter
from esdm2python.runtime import reaction as reaction_runtime
from support_c import run_app_driver

# --- the cause and the identity it mints -----------------------------------------------------


def test_a_reaction_mints_one_identity_and_a_request_a_new_one_each_time():
    # catches uuid4 for every create: a policy's create handled again opened a second subject
    assert reaction_runtime.cause() is None
    assert reaction_runtime.minted_id() != reaction_runtime.minted_id()
    cause = reaction_runtime.causation_id("policy_stock_first_copy_1", "137", 0)
    assert cause == "policy_stock_first_copy_1:137:0"
    with reaction_runtime.caused_by(cause):
        assert reaction_runtime.cause() == cause
        first, again = reaction_runtime.minted_id(), reaction_runtime.minted_id()
    with reaction_runtime.caused_by(reaction_runtime.causation_id("policy_stock_first_copy_1", "138", 0)):
        other_event = reaction_runtime.minted_id()
    with reaction_runtime.caused_by(reaction_runtime.causation_id("policy_stock_first_copy_1", "137", 1)):
        other_command = reaction_runtime.minted_id()
    assert first == again and uuid.UUID(first).version == 5
    assert len({first, other_event, other_command}) == 3
    assert reaction_runtime.cause() is None


# --- the outbound call's idempotency key ------------------------------------------------------


class _Mailer(BaseHTTPRequestHandler):
    keys: list = []

    def do_POST(self):  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        _Mailer.keys.append(self.headers.get("Idempotency-Key"))
        self.send_response(202)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.mark.parametrize("adapter", support.ADAPTERS)
def test_an_outbound_call_carries_its_reaction_as_the_idempotency_key(adapter, monkeypatch):
    # catches a call without a key: a handler that ran again after a crash sent the mail twice
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Mailer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _Mailer.keys = []
    try:
        monkeypatch.setenv("MAILER_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        external = types.ModuleType("external")
        exec(compile(support.files(adapter, "library")["shared/external.py"], "external.py", "exec"), external.__dict__)
        handler = external.HANDLERS[0]
        data = {"email": "jana@example.org", "title": "Momo", "dueAt": "2026-01-08"}
        sid = "handler_send_loan_reminder_1"
        for event_id in ("42", "42", "43"):
            handler["run"]("borrower-reminded", data, lambda index: reaction_runtime.causation_id(sid, event_id, index))
        handler["run"]("borrower-reminded", data)
    finally:
        server.shutdown()
    # the key is the call's causation id `<subscription>:<event>:<call index>`, as nimbus sends it
    assert _Mailer.keys == ["handler_send_loan_reminder_1:42:0", "handler_send_loan_reminder_1:42:0",
                            "handler_send_loan_reminder_1:43:0", None]
    workers = support.files(adapter, "library")["shared/workers.py"]
    assert "lambda index: reaction.causation_id(sid, event.id, index)" in workers


# --- both targets, against real stores -------------------------------------------------------

DRIVER = r'''
import json, uuid
from shared import reaction, store, workers
from shared.runtime import get_app
import policies

app = get_app()
out = {}
run = uuid.uuid4().hex[:8]  # an EventSourcingDB instance is shared: every subject and email is this run's own


def newest(suffix, subject=None):
    return [e for e in store.recent(500) if e.type.endswith(suffix) and (subject is None or e.subject == subject)]


def caused(suffix, cause):
    return len([e for e in newest(suffix) if e.causation_id == cause])


# a policy's event delivered twice: one copy
title = app.run_catalog_title("Momo", "Ende", "978-3", "Roman", 1973, ["Zeit"], "Mitte", 51.9, -12.4, f"I-{run}", "S-1")
cataloged = [e for e in newest("title-cataloged") if e.subject.endswith(title)][0]
policies.on_stock_first_copy(cataloged)
policies.on_stock_first_copy(cataloged)
cause = reaction.causation_id("policy_stock_first_copy_1", cataloged.id, 0)
out["copies"] = caused("copy-added", cause)
out["copy_subjects"] = len({e.subject for e in newest("copy-added") if e.causation_id == cause})

# a mutate caused twice by one reaction: one event
reader = app.run_register_reader("Jana", f"jana-{run}@example.org")
loan = app.run_open_loan(f"c-{run}", reader, f"jana-{run}@example.org", "Momo", "2099-03-01T17:00:00Z", "2099-02-26T08:00:00Z")
tidy = f"policy_tidy_1:{run}:0"
with reaction.caused_by(tidy):
    app.run_remind_borrower(loan)
    app.run_remind_borrower(loan)
out["reminded"] = caused("borrower-reminded", tidy)

# a process manager's command sent twice: one effect, both answers accepted
fine = {"id": f"loan-watch:{loan}:e7:0", "command": "charge-fine", "data": {"readerId": reader, "loanId": loan, "amount": 5}}
out["sends"] = [workers.send(fine), workers.send(fine)]
out["fines"] = caused("fine-charged", fine["id"])

# a plain request carries no cause
app.run_register_reader("Ben", f"ben-{run}@example.org")
out["request_cause"] = newest("reader-registered")[0].causation_id
print(json.dumps(out))
'''


def _reactions(tmp_path_factory, adapter) -> dict:
    return run_app_driver(tmp_path_factory.mktemp("once"), adapter, DRIVER)


@pytest.fixture(scope="module", params=[pytest.param(DjangoEventSourcingAdapter, marks=support.needs_pg),
                                        pytest.param(DjangoEventSourcingDbAdapter, marks=support.needs_esdb)],
                ids=["python", "python-esdb"])
def reactions(request, tmp_path_factory) -> dict:
    return _reactions(tmp_path_factory, request.param)


def test_a_policy_create_handled_twice_mints_one_subject(reactions):
    # catches the unguarded policy: its event delivered again after a crash added a second copy
    assert reactions["copies"] == 1 and reactions["copy_subjects"] == 1


def test_a_mutate_caused_twice_by_one_reaction_appends_once(reactions):
    # catches a mutate without a cause on its event: a command a reaction sent again was decided again
    assert reactions["reminded"] == 1


def test_a_process_manager_command_sent_twice_has_one_effect(reactions):
    # catches the outbox as the only guard: a crash after the send and before the outbox write
    # charged the fine twice
    assert reactions["sends"] == ["accepted", "accepted"]
    assert reactions["fines"] == 1


def test_a_request_writes_no_cause(reactions):
    # catches a cause leaking from a reaction's thread into a plain request
    assert reactions["request_cause"] is None
