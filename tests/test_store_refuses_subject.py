"""A read of a subject the event store itself refuses (HTTP 400) holds no events: the store's
own refusal is the malformed-subject answer, not an error, even past the app's own check."""

from __future__ import annotations

from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from support import files, needs_esdb, run_driver, store_env, write

_DRIVER = '''
import re
from shared import store
store._SUBJECT = re.compile(".*")  # the app's own check passes everything: the store decides
loaded = store.load("no subject at all")
print("EVENTS", len(loaded.events), loaded.version)
'''


@needs_esdb
def test_a_subject_the_store_refuses_reads_as_empty(tmp_path):
    # catches a store 400 on a read surfacing as a 500 instead of the unknown subject's answer
    adapter = DjangoEventSourcingDbAdapter()
    app = write(tmp_path, files(adapter, "library"))
    done = run_driver(app, _DRIVER, store_env(adapter))
    assert "EVENTS 0" in done.stdout, done.stdout + done.stderr
