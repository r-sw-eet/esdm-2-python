"""Helpers of the process-engine tests: an in-memory instance store with the contract of the
emitted `workers.InstanceStore`, an in-memory status store for the subscription registry, and
the real-store driver run of an emitted library app."""

from __future__ import annotations

import copy
import datetime as dt
import json

from esdm2python.runtime import process_manager as pm_engine


def _halt_of(record: dict):
    # the older engine stored a bare text; its tests run this store too
    reader = getattr(pm_engine, "halted_entry", None)
    return reader(record) if reader else (record.get("halted") or None)


class MemStore(pm_engine.RecordWrites):
    """`InstanceStore` in memory: a save writes one row with its `pending`, `next_due` and
    `halted` fields, the inbox keeps one item per (instance, position)."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.inbox: dict[tuple[str, int], dict] = {}
        self.saves = 0
        self.loaded: list[str] = []

    def load(self, key: str) -> dict | None:
        self.loaded.append(key)
        row = self.rows.get(key)
        return None if row is None else copy.deepcopy(row["record"])

    def save(self, record: dict) -> None:
        self.saves += 1
        self.rows[record["_id"]] = {"record": copy.deepcopy(record), "pending": pm_engine.pending(record),
                                    "next_due": pm_engine.next_due(record), "halted": _halt_of(record)}

    def record(self, key: str) -> dict:
        return self.rows[key]["record"]

    def due(self, now: dt.datetime) -> list[dict]:
        found = [r for r in self.rows.values() if r["next_due"] is not None and r["next_due"] <= now]
        return [copy.deepcopy(r["record"]) for r in sorted(found, key=lambda r: r["next_due"])]

    def with_outbox(self) -> list[dict]:
        return [copy.deepcopy(r["record"]) for r in self.rows.values() if r["pending"]]

    def with_parked(self) -> list[dict]:
        return [copy.deepcopy(r["record"]) for r in self.rows.values()
                if r["record"].get("parked") and r["halted"] is None and not r["pending"]]

    def halted(self, limit: int | None = None) -> list[dict]:
        found = [copy.deepcopy(r["record"]) for _, r in sorted(self.rows.items()) if r["halted"] is not None]
        return found if limit is None else found[:limit]

    def park(self, key: str, event: dict) -> bool:
        if (key, event["position"]) in self.inbox:
            return False
        self.inbox[(key, event["position"])] = copy.deepcopy(event)
        return True

    def parked(self, key: str) -> list[dict]:
        return [copy.deepcopy(e) for (k, _), e in sorted(self.inbox.items()) if k == key]

    def unpark(self, key: str, position: int) -> bool:
        return self.inbox.pop((key, position), None) is not None


class MemStatuses:
    """The registry's status port in memory, with MongoDB's dotted field names for `failures`."""

    def __init__(self) -> None:
        self.data: dict[str, dict] = {}

    def get(self, sid: str) -> dict | None:
        return copy.deepcopy(self.data.get(sid))

    def put(self, sid: str, fields: dict, unset: list[str]) -> None:
        row = self.data.setdefault(sid, {"id": sid})
        for name, value in fields.items():
            if "." in name:
                head, tail = name.split(".", 1)
                row.setdefault(head, {})[tail] = value
            else:
                row[name] = value
        for name in unset:
            head, _, tail = name.partition(".")
            if tail:
                row.get(head, {}).pop(tail, None)
            else:
                row.pop(head, None)

    def rows(self) -> list[dict]:
        return [copy.deepcopy(r) for r in self.data.values()]

    def move(self, sid: str, position: int) -> None:
        self.data.setdefault(sid, {"id": sid})["position"] = position

    def repair(self, sid: str, event_id, fields: dict, position: int | None = None) -> bool:
        row = self.data.get(sid)
        if row is None or row.get("state") != "halted" or row.get("event_id") != event_id:
            return False
        row.update(fields)
        row.pop("failures", None)
        if position is not None:
            row["position"] = max(row.get("position") or 0, position)
        return True


def run_app_driver(tmp_path, adapter, source: str, timeout: int = 240) -> dict:
    """Generate the library app on `adapter`, prepare its stores as the api role does, run
    `source` in it against the test stores and return the JSON object its last output line prints."""
    import support

    app = support.write(tmp_path, support.files(adapter, "library"))
    prepare = "from django.core.management import call_command\ncall_command('boot')\n"
    done = support.run_driver(app, prepare + source, {**support.store_env(adapter), "APP_ROLE": "worker"}, timeout)
    assert done.returncode == 0, (done.stdout[-2000:], done.stderr[-4000:])
    return json.loads(done.stdout.strip().splitlines()[-1])
