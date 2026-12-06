"""Every subscription takes a stored payload only when it has its type's declared shape: a wrong
type is refused, never coerced (1002 §15), so the failure rule counts it and halts."""

from __future__ import annotations

import types

import pytest

from support import ADAPTERS, files


class _Event:
    def __init__(self, data) -> None:
        self.id, self.type, self.data = "7", "library.title.title-cataloged", data


@pytest.fixture(params=ADAPTERS, ids=["python", "python-esdb"])
def events(request, monkeypatch):
    import sys

    module = types.ModuleType("shared.events")
    monkeypatch.setitem(sys.modules, "shared.events", module)
    exec(compile(files(request.param, "library")["shared/events.py"], "shared/events.py", "exec"), module.__dict__)
    return module


@pytest.mark.parametrize("payload", [{"id": 12345, "title": "X"}, {"id": "t1", "year": "1999"},
                                     {"id": "t1", "lat": "x"}, {"id": "t1", "year": True}, ["t1"]])
def test_a_payload_that_breaks_its_schema_is_refused_not_coerced(events, payload):
    # catches a decoder that applies `{"id": 12345}` or a string year as it came
    with pytest.raises(events.UndecodableEvent):
        events.decoded(_Event(payload))


def test_a_payload_of_the_declared_shape_is_taken(events):
    data = {"id": "t1", "title": "X", "year": 1999, "lat": 51.5, "subjects": ["a"]}
    assert events.decoded(_Event(data)) == data
