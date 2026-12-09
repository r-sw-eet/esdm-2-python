"""The rule "one user per e-mail" across all users, on the real event stores."""

from __future__ import annotations

from live import both, live_app

USERS = "0007-dynamic-consistency-boundary"
USER = """
import itertools
from shared import boundaries
boot()
started()
numbers = itertools.count(1)
def register(email):
    return post("/identity/register-user", {"email": email, "name": "N"})
def emails():
    return [e["data"]["email"] for e in events("accounts.user.registered")]
def rival(email):
    one = f"r{next(numbers)}"
    append("accounts.user.registered", f"/user/{one}", {"id": one, "email": email, "name": "R", "status": "active"})
    return lambda: append("accounts.user.removed", f"/user/{one}", {"id": one, "email": email, "status": "removed"})
"""


# blueprint-test: S3-boundary.guard-reads-only-its-instance
@both
def test_the_guard_of_an_append_sees_later_events_of_its_own_instance_only(target):
    with live_app(target, USERS) as app:
        got = app.ask(USER + """
while store.head() != 8:
    append("test.row.none", "/none/0")
rival("old@x")
read = []
def guarded(email, before):
    one = f"g{next(numbers)}"
    data = {"id": one, "email": email, "name": "G", "status": "active"}
    found = boundaries.plan([("accounts.user.registered", data)])
    at = store.head()
    precondition = store.guard(found, lambda stored: read.append([data["email"] for _, data in stored]))
    before()
    try:
        append("accounts.user.registered", f"/user/{one}", data, [precondition])
        return [at, "stored"]
    except store.PreconditionFailed:
        return [at, "lost race"]
return {"own": guarded("a@x", lambda: rival("a@x")), "older": guarded("old@x", lambda: None),
        "other": guarded("a1@x", lambda: rival("b@x"))[1],
        "type": guarded("a2@x", lambda: append("test.row.a", "/row/1", {"email": "a2@x"}))[1], "read": read}
""")
    assert got == {"read": [[], ["old@x"], [], []], "own": [9, "lost race"], "older": [10, "stored"], "other": "stored", "type": "stored"}


RACE = """
tries, inside = [], threading.local()
def race(subject, new, preconditions):
    if getattr(inside, "own", False):
        return
    inside.own = True
    tries.append(1)
    if len(tries) <= input:
        rival("a@x")()
    inside.own = False
on_store(append=race)
answer = register("a@x")
"""


# blueprint-test: S3-boundary.changed-boundary-is-read-again
@both
def test_a_boundary_that_changed_and_still_holds_lets_the_command_through(target):
    with live_app(target, USERS) as app:
        got = app.ask(USER + RACE + """
return {"status": answer.status, "tries": len(tries), "stored": len([e for e in events() if e["subject"] == "/user/" + answer.body["id"]])}
""", 1)
    assert got == {"status": 200, "tries": 2, "stored": 1}


# blueprint-test: R10-11.sixteen-lost-races-name-the-boundary
@both
def test_sixteen_lost_races_name_the_boundary(target):
    with live_app(target, USERS) as app:
        got = app.ask(USER + RACE + """
return {"status": answer.status, "body": answer.body, "tries": len(tries), "stored": len([e for e in events() if not e["subject"].startswith("/user/r")])}
""", 99)
    assert got == {"status": 409, "tries": 16, "stored": 0, "body": {
        "error": "CONFLICT", "message": "register-user lost 16 concurrent writes on one-user-per-email",
        "details": {"errorCode": "CONCURRENT_WRITE", "command": "register-user", "boundary": "one-user-per-email"}}}
