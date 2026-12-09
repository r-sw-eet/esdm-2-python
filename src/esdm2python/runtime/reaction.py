"""The reaction a command answers (proposal 1001 M9). A policy sends its command `caused_by`
`causation_id(<subscription>, <source event>, <command index>)`, a process manager by its
outbox command id; a request has no cause.

The cause is stored with every event the command writes. A create inside a reaction mints the
identity derived from that cause, so the same reaction handled again (a crash before its
cursor or its outbox moved) finds its subject taken by itself and answers as the first time,
and a mutate finds its cause among the subject's events: replay has no second effect.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import time
from uuid import NAMESPACE_URL, UUID, uuid5

_CAUSE: contextvars.ContextVar = contextvars.ContextVar("cause", default=None)


def causation_id(reactor: str, trigger: str, index: int) -> str:
    return f"{reactor}:{trigger}:{index}"


@contextlib.contextmanager
def caused_by(cause: str):
    token = _CAUSE.set(cause)
    try:
        yield
    finally:
        _CAUSE.reset(token)


def cause() -> str | None:
    """The reaction whose command runs on this thread, None for a request."""
    return _CAUSE.get()


def uuid7() -> UUID:
    """RFC 9562 version 7: 48-bit Unix milliseconds, then random bits, so a later id sorts later."""
    value = (time.time_ns() // 1_000_000) << 80 | int.from_bytes(os.urandom(10)) & ((1 << 80) - 1)
    value = value & ~(0xF << 76) | 0x7 << 76
    return UUID(int=value & ~(0x3 << 62) | 0x2 << 62)


_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid() -> str:
    """A correlation id of the app's own: 48-bit Unix milliseconds and 80 random bits, as 26 characters."""
    value = (time.time_ns() // 1_000_000) << 80 | int.from_bytes(os.urandom(10))
    return "".join(_CROCKFORD[value >> shift & 31] for shift in range(125, -5, -5))


def minted_from(cause: str) -> str:
    return str(uuid5(NAMESPACE_URL, cause))


def minted_id() -> str:
    """A minted identity: UUIDv7 for a request, UUIDv5 of the reaction's cause for its command."""
    current = _CAUSE.get()
    return str(uuid7()) if current is None else minted_from(current)
