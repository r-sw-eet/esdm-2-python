"""External systems (proposal 0010): the outbound request with its retry, the calls and event handlers of the
model, the token check of the inbound routes. Generated from the model and its wiring files; do not edit."""

from __future__ import annotations

import base64
import errno
import functools
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from shared import feel  # noqa: F401 - the calls of the model use it

HANDLER_ROUNDS = 2
HANDLER_ROUND_PAUSE_MS = 1000
OUTBOUND_TIMEOUT_MS = 10_000  # the whole call, its answer read to the end
# The system is overloaded or being deployed: a later attempt gets past it, like one without an answer.
TRANSIENT_STATUSES = (429, 502, 503, 504)
LOGGED_ANSWER_CHARS = 2000


class NotWired(RuntimeError):
    """A capability of the catalog without a declared call: it never silently does nothing."""


class CallFailed(RuntimeError):
    """A call that did not pass; transient only when no attempt got an answer that counts."""

    def __init__(self, message: str, transient: bool) -> None:
        super().__init__(message)
        self.transient = transient


@dataclass(frozen=True)
class Call:
    """One outbound call; `path` is the one of the wiring file, with its holes: what errors and logs may name."""

    system: str
    capability: str
    method: str
    path: str
    base_env: str
    base_url: str = ""
    auth: dict | None = None
    times: int = 1
    backoff: float = 0.0
    log_response: bool = False

    @property
    def name(self) -> str:
        return f"{self.system}.{self.capability}"

    def failed(self, reason: str, transient: bool = False) -> CallFailed:
        return CallFailed(f"{self.name} {self.method} {self.path}: {reason}", transient)


def _env(name: str) -> str:
    return os.environ.get(name, "")


# --- the values of a request, typed as the wiring declares them; a missing one stays null ---


def as_string(value):
    return value if value is None or isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def as_integer(value):
    return None if value is None else int(value) if isinstance(value, int) else int(float(value))


def as_number(value):
    return None if value is None else value if isinstance(value, (int, float)) else float(value)


def as_boolean(value):
    return None if value is None else bool(value)


def _filled(call: Call, values: dict) -> str:
    """The path with its holes filled; a value that would lead to another path is refused before anything is sent."""
    def segment(hole: re.Match) -> str:
        text = as_string(values[hole[1]]) or ""
        if text in ("", ".", ".."):
            raise call.failed(f"the path value {hole[1]} is {json.dumps(text)}")
        return urllib.parse.quote(text, safe="")

    return re.sub(r"\{([^{}]*)\}", segment, call.path)


# --- the request ---


class _Within(io.RawIOBase):
    """What a call reads, up to the end of its time: the timeout of a socket starts again with every byte."""

    def __init__(self, raw, sock, end: float) -> None:
        self.raw, self.sock, self.end = raw, sock, end

    def readable(self) -> bool:
        return True

    def readinto(self, buffer):
        left = self.end - time.monotonic()
        if left <= 0:
            raise TimeoutError("the answer took too long")
        self.sock.settimeout(left)
        return self.raw.readinto(buffer)

    def close(self) -> None:
        self.raw.close()
        super().close()


class _Answer(http.client.HTTPResponse):
    def __init__(self, sock, *args, end: float, **kwargs) -> None:
        super().__init__(sock, *args, **kwargs)
        self.fp = io.BufferedReader(_Within(self.fp.detach(), sock, end))


def _within(kind):
    def connection(host, timeout, **kwargs):
        opened = kind(host, timeout=timeout, **kwargs)
        opened.response_class = functools.partial(_Answer, end=time.monotonic() + timeout)
        return opened

    return connection


class _Http(urllib.request.HTTPHandler):
    def http_open(self, request):
        return self.do_open(_within(http.client.HTTPConnection), request)


class _Https(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_within(http.client.HTTPSConnection), request, context=self._context)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Another address never gets the body, the credential or the key of this one."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_Http, _Https, _NoRedirect)


def _open(request):
    try:
        return _OPENER.open(request, timeout=OUTBOUND_TIMEOUT_MS / 1000)
    except urllib.error.HTTPError as answer:
        return answer


def _headers(auth: dict | None, key: str | None) -> dict:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if auth is not None:
        secret = _env(auth["env"])
        if auth["kind"] == "bearer":
            headers["Authorization"] = f"Bearer {secret}"
        elif auth["kind"] == "basic":
            headers["Authorization"] = "Basic " + base64.b64encode(secret.encode()).decode()
        else:
            headers[auth["header"]] = secret
    return headers if key is None else {**headers, "Idempotency-Key": key}


def _word(error: BaseException) -> str:
    """One word for an attempt without a status. The text of the client holds the filled URL, so it is never told."""
    reason = getattr(error, "reason", None)
    cause = reason if isinstance(reason, BaseException) else error
    if isinstance(cause, TimeoutError):
        return "timeout"
    if isinstance(cause, socket.gaierror) or isinstance(cause, (ValueError, http.client.InvalidURL)) \
            and not isinstance(cause, ssl.SSLError):
        return "dns"
    if isinstance(cause, ssl.SSLError):
        return "tls"
    unreachable = (errno.EHOSTUNREACH, errno.ENETUNREACH)
    refused = isinstance(cause, ConnectionRefusedError) or isinstance(cause, OSError) and cause.errno in unreachable
    return "refused" if refused else "reset"


def _log(line: dict) -> None:
    print(json.dumps(line), flush=True)


def send(call: Call, params: dict, body: dict | None, key: str | None = None) -> int:
    """The HTTP request with the declared retry; every attempt is one structured log line."""
    base = _env(call.base_env) or call.base_url
    # A call that can only be refused, or that has no address, never leaves the app.
    if call.auth is not None and not _env(call.auth["env"]):
        raise call.failed(f"{call.auth['env']} is not set")
    if not base:
        raise call.failed(f"{call.base_env} is not set")
    url = base.rstrip("/") + _filled(call, params)
    data = None if body is None else json.dumps(body).encode()
    last, counts = "", False
    for attempt in range(1, call.times + 1):
        status, line = 0, {"externalCall": call.name, "attempt": attempt}
        try:
            request = urllib.request.Request(url, data=data, method=call.method, headers=_headers(call.auth, key))
            with _open(request) as response:
                status = response.status
                counts = counts or status not in TRANSIENT_STATUSES
                # A cut-off body is an unknown outcome; the same key keeps the next attempt safe.
                answer = response.read().decode("utf-8", "replace")
            _log(line | {"status": status} | ({"answer": answer[:LOGGED_ANSWER_CHARS]} if call.log_response else {}))
            if 200 <= status < 300:
                return status
            last = f"HTTP {status}"
        except (OSError, ValueError, http.client.HTTPException) as error:
            last = "broken-answer" if status else _word(error)
            _log(line | {"status": status, "error": last})
        if attempt < call.times:
            time.sleep(call.backoff * attempt)
    raise call.failed(last, not counts)


# --- event handlers ---


def run_effects(handler: str, effects: list, event: dict, key) -> None:
    """Each call of a handler after the event is stored, under the key `key(index)`; a failed one is made once
    more, then it is the failure of the subscription."""
    for index, effect in enumerate(effects):
        for round_ in range(1, HANDLER_ROUNDS + 1):
            try:
                effect(event=event, key=key(index))
                break
            except CallFailed as error:
                _log({"handler": handler, "round": round_, "of": HANDLER_ROUNDS, "error": str(error)})
                if round_ == HANDLER_ROUNDS:
                    raise
                time.sleep(HANDLER_ROUND_PAUSE_MS / 1000)


def handle(handler: dict, event: dict, event_id: str, key) -> None:
    """One event of a handler; one whose constraint does not hold makes no call, and the event is done."""
    for name, holds in handler["constraints"]:
        if not holds(event):
            _log({"handler": handler["name"], "event": event_id, "skipped": name})
            return
    run_effects(handler["name"], handler["effects"], event, key)


# --- inbound routes ---


def signature_ok(kind: str, env: str, header_value: str | None, raw: bytes) -> bool:
    """hmac: hex SHA-256 of the raw body under the secret (a `sha256=` prefix is accepted);
    bearer: the Authorization header carries the secret. A missing secret refuses everything."""
    secret = _env(env)
    if not secret or not header_value:
        return False
    if kind == "bearer":
        given = header_value[7:] if header_value.startswith("Bearer ") else ""
        return hmac.compare_digest(given.encode(), secret.encode())
    given = header_value[7:] if header_value.startswith("sha256=") else header_value
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(given.strip().lower().encode(), expected.encode())


def fingerprint(path: str, raw: bytes) -> str:
    """The identity of a webhook call for `idempotent: true`: its path and its raw body."""
    return hashlib.sha256(path.encode() + b"\n" + raw).hexdigest()


def inbound_causation(fingerprint_: str) -> str:
    """Names the command of a webhook call like one of a reaction, so the event store knows a repeat of it."""
    return f"inbound:{fingerprint_}"
