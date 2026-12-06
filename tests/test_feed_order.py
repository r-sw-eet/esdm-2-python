"""Feed order on the PostgreSQL target, against a real database: a feed follows `id > cursor`,
and ids are drawn when a row is inserted, so a writer that draws id N and commits after the
writer of N+1 would let a reader pass N for good. Every append takes the append lock before
it draws its id; a reader running during many concurrent appends sees every event once."""

from __future__ import annotations

import json

from support import ADAPTERS, files, needs_pg, run_driver, store_env, write

DRIVER = r'''
import json, threading
from shared import store
from shared.events import DomainEvent

store.prepare()
stop = threading.Event()
seen = []


def read():
    position = -1
    while True:
        last = stop.is_set()
        rows = store._after(position, None, 50)
        for row in rows:
            position = int(row[0])
            seen.append(position)
        if last and not rows:
            return


def append(worker):
    for n in range(40):
        subject = f"/task/w{worker}-{n}"
        store.append(subject, [DomainEvent("todo.task.task-added", {"id": subject, "title": "x"})],
                     [store.is_subject_pristine(subject)])


reader = threading.Thread(target=read)
reader.start()
writers = [threading.Thread(target=append, args=(w,)) for w in range(8)]
for t in writers:
    t.start()
for t in writers:
    t.join()
stop.set()
reader.join()
stored = [int(r[0]) for r in store._execute("SELECT id FROM eventstore ORDER BY id")]
print(json.dumps({"seen": seen, "stored": stored}))
'''


@needs_pg
def test_a_reader_during_concurrent_appends_sees_every_event_once_in_order(tmp_path):
    # catches an append that draws its id before the lock: a late commit is passed for good
    app = write(tmp_path, files(ADAPTERS[0], "todo"))
    done = run_driver(app, DRIVER, store_env(ADAPTERS[0]))
    assert done.returncode == 0, done.stderr[-3000:]
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert len(result["stored"]) == 8 * 40
    assert result["seen"] == result["stored"]
