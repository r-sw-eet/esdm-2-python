"""A caller's id is the family's safe id (blueprint assert_safe_id, round 3): ASCII letters, digits,
`_` and `-`, the subject segment alphabet EventSourcingDB accepts. A refused id answers INVALID_ID
with the family's message. A subject outside that alphabet given to the EventSourcingDB store
itself is refused as INVALID_ID too, never a 500."""

from __future__ import annotations

import json

import pytest

import support
from support import ADAPTERS

_DRIVER = r'''
import json
from django.core.management import call_command
call_command("boot")
from shared import store, write
from shared.errors import InvalidId
from shared.events import DomainEvent

answers = {}
for identity in ["a.b~c", "x_y-z", ".", "..", "a/b", "a b", ""]:
    try:
        write.assert_safe_id(identity)
        answers[identity] = "ok"
    except InvalidId as error:
        answers[identity] = [error.error_code, str(error)]
subject = "/copy/a.b~c"
try:
    store.append(subject, [DomainEvent("library.copy.copy-shelved", {"id": "a.b~c", "status": "available"})],
                 [store.is_subject_pristine(subject)])
    stored = len(store.load(subject).events)
except InvalidId as error:
    stored = [error.error_code, str(error)]
print("RESULT" + json.dumps({"answers": answers, "stored": stored}))
'''


@pytest.mark.parametrize("adapter", [pytest.param(ADAPTERS[0], marks=support.needs_pg, id="postgres"),
                                     pytest.param(ADAPTERS[1], marks=support.needs_esdb, id="esdb")])
def test_only_letters_digits_underscore_and_hyphen_are_safe(tmp_path, adapter):
    # catches the wider `[A-Za-z0-9._~-]` set (an id one store holds and the other refuses) and
    # `.`/`..` taken as an id (a subject that walks up a path)
    app = support.write(tmp_path, support.files(adapter, "library"))
    done = support.run_driver(app, _DRIVER, {**support.store_env(adapter), "APP_ROLE": "api"}, timeout=120)
    line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, done.stdout[-1500:] + done.stderr[-1500:]
    out = json.loads(line[len("RESULT"):])
    refused = ["INVALID_ID", "The id may only hold letters, digits, _ and -"]
    assert out["answers"] == {"a.b~c": refused, "x_y-z": "ok", ".": refused, "..": refused, "a/b": refused,
                              "a b": refused, "": refused}
    # EventSourcingDB refuses `.` and `~` in a subject: such an id answers INVALID_ID there, never a 500
    assert out["stored"] == (1 if adapter is ADAPTERS[0] else refused)
