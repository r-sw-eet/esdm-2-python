"""Runs a test inside a generated app on real stores of its own, once per target."""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest
import stores
from family_app import BOTH, ESDB, POSTGRES, app_env, ask_in, family_app, model_app, ops_in, write_files

HERE = Path(__file__).resolve().parent
KIT = {name: (HERE / name).read_text() for name in ("kit.py", "proxy.py", "telemetry.py")}

both = pytest.mark.parametrize("target", BOTH)
on_esdb = pytest.mark.parametrize("target", [ESDB])
on_postgres = pytest.mark.parametrize("target", [POSTGRES])


def free_port() -> int:
    """A port nobody listens on."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        return listener.getsockname()[1]


class Started:
    """A process of the app with everything it printed."""

    def __init__(self, folder: Path, env: dict[str, str], command: list[str]) -> None:
        self.child = subprocess.Popen(command, cwd=folder, env=app_env(env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      text=True, start_new_session=True)
        self._lines: list[str] = []
        self._reader = threading.Thread(target=lambda: self._lines.extend(iter(self.child.stdout.readline, "")), daemon=True)
        self._reader.start()

    def output(self) -> str:
        return "".join(self._lines)

    def exit(self, seconds: float = 60) -> int:
        code = self.child.wait(seconds)
        self._reader.join(5)
        return code

    def signal(self, number: int) -> None:
        """To the process and every one it started."""
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.child.pid, number)

    def stop(self) -> None:
        self.signal(signal.SIGKILL)
        self.child.wait()


class App:
    def __init__(self, target: str, folder: Path, files: dict[str, str], env: dict[str, str]) -> None:
        self.target, self.folder, self.files, self.env = target, folder, files, env
        self._started: list[Started] = []

    def ask(self, body: str, input=None, env: dict[str, str] | None = None):
        """Runs a body in a new process of the app; everything of `tests/kit.py` is in scope."""
        return ask_in(self.folder, "from kit import *\n" + body, input, {**self.env, **(env or {})})

    def ops(self, *args: str) -> dict:
        return ops_in(self.folder, list(args), self.env)

    def run(self, *command: str, **env: str) -> Started:
        started = Started(self.folder, {**self.env, **env}, list(command))
        self._started.append(started)
        return started

    def manage(self, command: str, **env: str) -> Started:
        return self.run(sys.executable, "manage.py", command, **env)

    def stop(self) -> None:
        for started in self._started:
            started.stop()


@contextlib.contextmanager
def live_app(target: str, example: str = "library", *, model: str | None = None, edits=(), env: dict[str, str] | None = None,
             events: bool = True, change=None):
    """An app with an empty event store and an empty read store of its own. With `events` false it reads
    and writes no event, and gets no event store of its own."""
    files = family_app(example, target, edits) if model is None else model_app(model, target)
    if change is not None:
        change(files)
    with contextlib.ExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="esdm-live-", ignore_cleanup_errors=True)))
        write_files(folder, files | KIT)
        own = stores.mongo()
        if target == POSTGRES:
            own |= stores.postgres()
        stack.callback(stores.drop, own)
        if target == ESDB:
            own |= stack.enter_context(stores.FreshEventSourcingDb()) if events else stores.esdb()
        app = App(target, folder, files, own | {"OPS_HEARTBEAT": str(folder / "worker.alive"), **(env or {})})
        stack.callback(app.stop)
        yield app


def opened(app: App, port: int, **env: str) -> Started:
    """The api role of the app behind its real web server."""
    (app.folder / "gunicorn.local.py").write_text(
        (app.folder / "gunicorn.conf.py").read_text() + f'bind = "127.0.0.1:{port}"\n')
    return app.run(str(Path(sys.executable).parent / "gunicorn"), "-c", "gunicorn.local.py",
                   DJANGO_SETTINGS_MODULE="config.production", **env)
