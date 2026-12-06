"""At boot a store host that does not resolve ends the process with 78, whichever way the
resolver says so: a compose network's resolver answers EAI_AGAIN, a host's own EAI_NONAME."""

from __future__ import annotations

import ast
import socket

import pytest

from support import ADAPTERS, files


def _unknown_host():
    source = files(ADAPTERS[0], "library")["shared/app.py"]
    wanted = {"_UNRESOLVED", "_unknown_host"}
    nodes = [n for n in ast.parse(source).body
             if (isinstance(n, ast.FunctionDef) and n.name in wanted)
             or (isinstance(n, ast.Assign) and {getattr(t, "id", "") for t in n.targets} & wanted)]
    scope: dict = {"socket": socket}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "app", "exec"), scope)
    return scope["_unknown_host"]


@pytest.mark.parametrize("errno", [socket.EAI_AGAIN, socket.EAI_NONAME], ids=["EAI_AGAIN", "EAI_NONAME"])
def test_a_store_host_that_does_not_resolve_is_a_configuration_error(monkeypatch, errno):
    # catches a boot probe that maps only "not found" and waits for ever inside a compose network
    unknown_host = _unknown_host()

    def lookup(host, *_args):
        raise socket.gaierror(errno, "no such host")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    assert unknown_host("w3-no-such-store") is True


def test_a_host_that_resolves_is_not_unknown(monkeypatch):
    unknown_host = _unknown_host()
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *_args: [("addr",)])
    assert unknown_host("readstore") is False
