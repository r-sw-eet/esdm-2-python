"""The production web server of both targets (generator option `server`). Each test names the
wrong implementation it catches."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from esdm2python.cli import main
from esdm2python.adapters.django import DjangoEventSourcingAdapter
from support import ADAPTERS
from support_a import EXAMPLES, servers_files

_files = servers_files


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_default_image_serves_with_gunicorn_gthread(adapter):
    # catches an image still on `manage.py runserver`, or gunicorn on sync workers
    files = _files(adapter)
    assert "runserver" not in files["Dockerfile"]
    assert files["Dockerfile"].rstrip().endswith('exec sh start.sh"]')
    api = files["start.sh"].split("api)", 1)[1].split(";;", 1)[0]
    assert api.strip().endswith("exec sh serve.sh")
    assert "exec gunicorn -c gunicorn.conf.py" in files["serve.sh"]
    conf = files["gunicorn.conf.py"]
    assert 'worker_class = "gthread"' in conf
    assert 'os.environ.get("WEB_CONCURRENCY") or max(1, min(math.ceil(float(os.environ.get("APP_CPUS") or 1)), 8))' in conf
    assert 'int(os.environ.get("GUNICORN_THREADS", 4))' in conf
    assert "keepalive = " in conf and "timeout = " in conf
    assert 'bind = "0.0.0.0:8000"' in conf
    assert "gunicorn>=" in files["requirements.txt"] and "granian" not in files["requirements.txt"]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_gunicorn_spreads_kept_alive_clients_over_its_workers(adapter):
    # catches the default 1000 connections per worker: 16 kept-alive bench clients sat on two
    # of 49 workers, so every read queued behind one interpreter lock (3 q/s, p95 28 s)
    scope: dict = {}
    exec(compile(_files(adapter)["gunicorn.conf.py"], "gunicorn.conf.py", "exec"), scope)
    assert scope["worker_class"] == "gthread"
    assert scope["threads"] < scope["worker_connections"] <= scope["threads"] + 1
    # every web thread keeps a database connection: all of them must fit max_connections=500
    assert scope["workers"] * scope["threads"] <= 400


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_granian_serves_wsgi_with_overridable_workers(adapter):
    # catches granian on its default rsgi interface (Django is WSGI) or with fixed workers
    files = _files(adapter, server="granian")
    serve = files["serve.sh"]
    assert "--interface wsgi" in serve and "--port 8000" in serve
    assert 'GRANIAN_WORKERS="${GRANIAN_WORKERS:-${WEB_CONCURRENCY:-$procs}}"' in serve
    assert 'GRANIAN_BLOCKING_THREADS="${GRANIAN_BLOCKING_THREADS:-4}"' in serve
    assert "--workers" not in serve  # a CLI flag would beat the env override
    assert "gunicorn.conf.py" not in files
    assert "granian>=" in files["requirements.txt"] and "gunicorn" not in files["requirements.txt"]


def _granian_budget(serve: str, tmp_path: Path, cpus: float, **env: str) -> dict[str, int]:
    # run serve.sh against a stand-in `nproc` and `granian` that print what granian would get
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "nproc").write_text(f"#!/bin/sh\necho {cpus}\n")
    (bin_dir / "granian").write_text(
        '#!/bin/sh\necho "$GRANIAN_WORKERS $GRANIAN_BLOCKING_THREADS ${GRANIAN_BACKPRESSURE:-1024}"\n'
    )
    for tool in ("nproc", "granian"):
        (bin_dir / tool).chmod(0o755)
    (tmp_path / "serve.sh").write_text(serve)
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("GRANIAN_", "WEB_CONCURRENCY", "APP_CPUS"))}
    done = subprocess.run(
        ["sh", "serve.sh"], cwd=tmp_path, capture_output=True, text=True,
        env={**clean, "APP_CPUS": str(cpus), **env, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
    )
    assert done.returncode == 0, done.stderr
    workers, threads, backpressure = map(int, done.stdout.split())
    return {"workers": workers, "threads": threads, "connections": backpressure}


def _gunicorn_budget(conf: str, cpus: float, monkeypatch) -> dict[str, int]:
    for name in ("WEB_CONCURRENCY", "GUNICORN_THREADS", "GUNICORN_WORKER_CONNECTIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_CPUS", str(cpus))
    scope: dict = {}
    exec(compile(conf, "gunicorn.conf.py", "exec"), scope)
    return {"workers": scope["workers"], "threads": scope["threads"], "connections": scope["worker_connections"]}


@pytest.mark.parametrize("adapter", ADAPTERS)
@pytest.mark.parametrize("cpus", [1, 1.5, 2, 24])
def test_granian_gets_the_process_budget_of_gunicorn(adapter, cpus, tmp_path, monkeypatch):
    # catches granian on one process per cpu (24 against gunicorn's 49 on the bench box): the
    # server variant then measured half the processes, not the server
    gunicorn = _gunicorn_budget(_files(adapter)["gunicorn.conf.py"], cpus, monkeypatch)
    granian = _granian_budget(_files(adapter, server="granian")["serve.sh"], tmp_path, cpus)
    assert (granian["workers"], granian["threads"]) == (gunicorn["workers"], gunicorn["threads"])
    assert granian["workers"] * granian["threads"] <= 400  # max_connections=500 of the store


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_granian_keeps_no_tight_connection_cap(adapter, tmp_path):
    # catches GRANIAN_BACKPRESSURE=threads+1: a connection queued at a full process waited for
    # a permit, and conform's concurrent creates timed out after 60 s on both targets
    serve = _files(adapter, server="granian")["serve.sh"]
    assert "--backpressure" not in serve and "export GRANIAN_BACKPRESSURE" not in serve
    assert _granian_budget(serve, tmp_path, 24)["connections"] == 1024  # granian's own default


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_granian_budget_follows_the_overrides(adapter, tmp_path):
    # catches overrides dropped by the computed default
    serve = _files(adapter, server="granian")["serve.sh"]
    budget = _granian_budget(serve, tmp_path, 24, WEB_CONCURRENCY="7", GRANIAN_BLOCKING_THREADS="2")
    assert (budget["workers"], budget["threads"]) == (7, 2)
    assert _granian_budget(serve, tmp_path, 24, GRANIAN_WORKERS="3", WEB_CONCURRENCY="7")["workers"] == 3


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_container_runs_production_settings_with_debug_off(adapter, tmp_path):
    # catches DEBUG left on in the image, hosts not taken from the environment, or a 500
    # whose traceback never reaches the log
    files = _files(adapter, name="todo")
    assert "ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DJANGO_SETTINGS_MODULE=config.production" in files["Dockerfile"]
    assert 'APP_DEBUG: "1"' not in files["compose.yaml"]
    for path in ("config/__init__.py", "config/settings.py", "config/production.py"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(files[path])
    assert '"loggers": {"django": {"handlers": ["console"], "level": "ERROR"}}' in files["config/production.py"]
    probe = "import config.production as p; print(p.DEBUG, p.ALLOWED_HOSTS)"
    env = {**os.environ, "APP_DEBUG": "1", "ALLOWED_HOSTS": "api.example, 127.0.0.1"}
    out = subprocess.run([sys.executable, "-c", probe], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "False ['api.example', '127.0.0.1']"


# the worker role's files; the rule defines the heartbeat thread and the PostgreSQL store the
# listener a feed's first wait starts, so only the worker ever starts them
_WORKER_FILES = {"shared/management/commands/worker.py", "shared/subscriptions.py", "shared/store.py"}


@pytest.mark.parametrize("adapter", ADAPTERS)
@pytest.mark.parametrize("server", ["gunicorn", "granian"])
def test_background_loops_run_once_outside_the_web_workers(adapter, server):
    # catches a loop started per web worker (server hook, AppConfig.ready, serve.sh) or one
    # that moved into the api role
    files = _files(adapter, server=server)
    serve = files["serve.sh"] + files.get("gunicorn.conf.py", "")
    for hook in ("manage.py", "worker\n", "worker ", "post_fork", "when_ready", "on_starting", "post_worker_init"):
        assert hook not in serve
    assert not [p for p, text in files.items() if "def ready(" in text or ("Thread(" in text and p not in _WORKER_FILES)]
    api = files["start.sh"].split("api)", 1)[1].split(";;", 1)[0]
    assert "worker" not in api
    services = yaml.safe_load(files["compose.yaml"])["services"]
    assert [n for n, svc in services.items() if (svc.get("environment") or {}).get("APP_ROLE") == "worker"] == ["worker"]


def test_an_unknown_server_is_refused(tmp_path, capsys):
    # catches a typo silently falling back to the default server
    with pytest.raises(ValueError):
        _files(DjangoEventSourcingAdapter, server="uwsgi")
    with pytest.raises(SystemExit):
        main(["generate", str(EXAMPLES / "todo"), "-o", str(tmp_path), "--server", "uwsgi"])


def test_the_cli_flag_overrides_the_config(tmp_path):
    # catches a `--server` flag that never reaches the adapter
    assert main(["generate", str(EXAMPLES / "todo"), "-o", str(tmp_path), "--server", "granian"]) == 0
    serve = next(tmp_path.rglob("serve.sh")).read_text()
    assert "exec granian" in serve


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_each_worker_imports_the_urlconf_at_boot(adapter, tmp_path):
    # catches a worker that imports every view on its first request: half a second per fresh
    # worker, the long tail of a write burst on both servers
    pytest.importorskip("django")
    config = tmp_path / "config"
    config.mkdir()
    (config / "__init__.py").write_text("")
    (config / "wsgi.py").write_text(_files(adapter)["config/wsgi.py"])
    (config / "settings.py").write_text('SECRET_KEY = "x"\nROOT_URLCONF = "config.urls"\nINSTALLED_APPS = []\n')
    (config / "urls.py").write_text('import os\nos.environ["URLCONF_LOADED"] = "1"\nurlpatterns = []\n')
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared/__init__.py").write_text("")
    (tmp_path / "shared/otel.py").write_text(_files(adapter)["shared/otel.py"])
    probe = "import os, config.wsgi; print(os.environ.get('URLCONF_LOADED', '0'))"
    env = {**os.environ, "DJANGO_SETTINGS_MODULE": "config.settings", "PYTHONPATH": os.pathsep.join([str(tmp_path), *sys.path])}
    done = subprocess.run([sys.executable, "-c", probe], cwd=tmp_path, capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "1"


def _listening(monkeypatch, listeners: int | None, want: str | None):
    scope: dict = {}
    exec(compile(_files(DjangoEventSourcingAdapter)["shared/listening.py"], "shared/listening.py", "exec"), scope)
    scope["listeners"] = lambda: listeners
    if want is None:
        monkeypatch.delenv("WEB_LISTENERS", raising=False)
    else:
        monkeypatch.setenv("WEB_LISTENERS", want)
    return scope


def test_readiness_waits_until_every_granian_process_listens(monkeypatch):
    # catches /_dev/catalog answering 200 while 2 of 49 processes listened: the bench's 16
    # kept-alive connections sat on 3 processes and searches fell from 196 to 69 q/s
    assert _listening(monkeypatch, 2, "49")["all_up"]() is False
    ready = _listening(monkeypatch, 49, "49")
    assert ready["all_up"]() is True
    ready["listeners"] = lambda: 0  # once ready, a process stays ready
    assert ready["all_up"]() is True
    assert _listening(monkeypatch, 0, None)["all_up"]() is True  # one shared socket (gunicorn)
    assert _listening(monkeypatch, None, "49")["all_up"]() is True  # no /proc: cannot tell
    listens = _listening(monkeypatch, 0, None)["_listens"]
    assert listens("0: 00000000:1F40 00000000:0000 0A 0 0".split())
    assert not listens("0: 00000000:1F40 0100007F:9C40 01 0 0".split())
    assert not listens("0: 00000000:1F41 00000000:0000 0A 0 0".split())


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_granian_announces_its_socket_count_and_the_catalog_waits(adapter, tmp_path):
    # catches a serve.sh that never tells the app how many sockets granian binds, or a catalog
    # view (the readiness signal) that answers before asking
    serve = _files(adapter, server="granian")["serve.sh"]
    assert 'export WEB_LISTENERS="$GRANIAN_WORKERS"' in serve
    assert serve.index("WEB_LISTENERS") < serve.index("exec granian")
    assert "WEB_LISTENERS" not in _files(adapter)["serve.sh"]
    views = next(t for p, t in _files(adapter).items() if p.endswith("views.py") and "def dev_catalog(" in t)
    body = views.split("def dev_catalog(", 1)[1].split("\ndef ", 1)[0]
    assert body.index("all_up()") < body.index("catalog.json") and "status=503" in body
