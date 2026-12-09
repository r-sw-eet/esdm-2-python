"""The production web server of the emitted app, shared by both Django targets.

Generator option `server` (esdmgen.yaml `options.server`, or `generate --server`):
`gunicorn` (default, gthread workers) or `granian` (WSGI interface). Both serve
`config.wsgi:application` on port 8000 with `config.production` settings. The image starts
`start.sh`, which runs the api role's boot steps (store probes, schema, indexes) and then the
server; subscriptions run in the worker role only, so no web worker starts one.
"""

from __future__ import annotations

SERVERS = ("gunicorn", "granian")
DEFAULT = "gunicorn"

REQUIREMENTS = {
    "gunicorn": "gunicorn>=23,<28\n",
    "granian": "granian>=2.5,<3\n",
}

START = "exec sh start.sh"
SERVE = "exec sh serve.sh"

PRODUCTION_SETTINGS = '''"""Settings the container runs with: DEBUG off, hosts from the environment."""

import os

from config.settings import *  # noqa: F401,F403

DEBUG = False
ALLOWED_HOSTS = [h.strip() for h in os.environ.get("ALLOWED_HOSTS", "*").split(",") if h.strip()]
'''

GUNICORN_CONF = '''"""gunicorn settings; WEB_CONCURRENCY, GUNICORN_THREADS and GUNICORN_TIMEOUT override them."""

import math
import os

bind = "0.0.0.0:8000"
wsgi_app = "config.wsgi:application"
worker_class = "gthread"
# one interpreter per core of the container's own share (APP_CPUS), at most 8: a container still
# sees every core of the host
workers = int(os.environ.get("WEB_CONCURRENCY") or max(1, min(math.ceil(float(os.environ.get("APP_CPUS") or 1)), 8)))
threads = int(os.environ.get("GUNICORN_THREADS", 4))
# connections to a PostgreSQL event store: 10 for all processes together
os.environ.setdefault("DB_POOL_SIZE", str(max(1, 10 // workers)))
# an idle kept-alive connection counts too, and a process at this limit accepts nothing more
worker_connections = int(os.environ.get("GUNICORN_WORKER_CONNECTIONS", 1000))
# above a client pool's idle timeout (90 s in hyper/reqwest): closing an idle connection first
# races the client's next POST on it, which fails as "connection closed before message completed"
keepalive = int(os.environ.get("GUNICORN_KEEPALIVE", 120))
# a command projects and reacts on the request path; 30 s leaves room for a long drain
timeout = int(os.environ.get("GUNICORN_TIMEOUT", 30))
# requests in work may finish for this long on a stop; compose.yaml gives the container 15 s
graceful_timeout = 8
accesslog = None
errorlog = "-"
'''

SERVE_SH = {
    "gunicorn": '''#!/bin/sh
# The web server only: startup steps run before it, background loops in their own services.
exec gunicorn -c gunicorn.conf.py
''',
    "granian": '''#!/bin/sh
# The web server only: startup steps run before it, background loops in their own services.
# the budget of gunicorn.conf.py (one process per core of APP_CPUS, at most 8), so the server option
# measures the server and not a process count
procs=$(awk -v c="${APP_CPUS:-1}" 'BEGIN { n = int(c); if (n < c) n++; if (n < 1) n = 1; if (n > 8) n = 8; print n }')
export GRANIAN_WORKERS="${GRANIAN_WORKERS:-${WEB_CONCURRENCY:-$procs}}"
# connections to a PostgreSQL event store: 10 for all processes together
share=$((10 / GRANIAN_WORKERS))
[ "$share" -gt 0 ] || share=1
export DB_POOL_SIZE="${DB_POOL_SIZE:-$share}"
export GRANIAN_BLOCKING_THREADS="${GRANIAN_BLOCKING_THREADS:-4}"
# no per-process connection cap (GRANIAN_BACKPRESSURE): a connection queued at a full process
# waits there for a free permit, and concurrent writes then timed out after 60 s
# each process binds its own socket: /health/ready stays 503 until all of them listen
export WEB_LISTENERS="$GRANIAN_WORKERS"
exec granian --interface wsgi --host 0.0.0.0 --port 8000 --http 1 --workers-kill-timeout 8 config.wsgi:application
''',
}


LISTENING = '''"""Readiness of a web server that binds one socket per process (granian on Linux).

A client that connects while only the first processes listen keeps those connections alive for
its whole run, so its load never reaches the processes that started later.
`WEB_LISTENERS` (set by serve.sh) is how many sockets on port 8000 make the server ready."""

from __future__ import annotations

import os

_PORT = ":1F40"  # 8000 as /proc/net/tcp writes it
_LISTEN = "0A"
_ready = False


def listeners() -> int | None:
    count = 0
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as rows:
                next(rows, None)
                count += sum(1 for row in rows if _listens(row.split()))
        except OSError:
            if table.endswith("tcp"):
                return None
    return count


def _listens(fields: list[str]) -> bool:
    return len(fields) > 3 and fields[1].endswith(_PORT) and fields[3] == _LISTEN


def all_up() -> bool:
    """True once every server process listens; a server sharing one socket is up at once."""
    global _ready
    if not _ready:
        want = int(os.environ.get("WEB_LISTENERS") or 1)
        found = listeners() if want > 1 else want
        _ready = found is None or found >= want  # without /proc the wait cannot be told
    return _ready
'''


def choose(options: dict | None) -> str:
    server = str((options or {}).get("server") or DEFAULT)
    if server not in SERVERS:
        raise ValueError(f"unknown server {server!r}: choose one of {', '.join(SERVERS)}")
    return server


def requirements(base: str, server: str) -> str:
    return base + REQUIREMENTS[server]


def dockerfile(base: str, start: str) -> str:
    # the server itself is chosen in serve.sh; the image starts the role script, which starts it last
    if START not in base or "DJANGO_SETTINGS_MODULE=config.production" not in base:
        raise ValueError("the Dockerfile template must start start.sh with production settings")
    if SERVE not in start:
        raise ValueError("start.sh must end the api role in serve.sh")
    return base


def add_files(project, server: str) -> None:
    project.add("config/production.py", PRODUCTION_SETTINGS)
    project.add("serve.sh", SERVE_SH[server])
    project.add("shared/listening.py", LISTENING)
    if server == "gunicorn":
        project.add("gunicorn.conf.py", GUNICORN_CONF)
