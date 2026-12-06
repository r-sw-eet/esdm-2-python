"""Proposal 0010: external systems, generator side.

Loads the wiring files (`external-systems/outbound/*.yaml`, `external-systems/inbound/*.yaml`),
validates them against the catalog (E1-E6, W1-W3) and renders the store-neutral
`shared/external.py`: one typed function per outbound call, a throwing stub per unwired
capability, the event handlers that call them, and the inbound routes. The Django views for
the routes and the dispatch of the route's command are per target.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from .feel import FeelError, compile_to_python, parse
from .model import Command, EventHandler, Model
from .names import snake

_SECRETISH = re.compile(r"^(sk|pk|rk|xkey|key|tok)[-_]|^[A-Za-z0-9+/]{32,}={0,2}$", re.IGNORECASE)
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
_BASE_ENV = re.compile(r"^\$\{([A-Z][A-Z0-9_]*)\}$")
HANDLER_ROUNDS = 2


def load_wiring(directory: Path | None) -> tuple[dict[str, dict], dict[str, dict], list[str]]:
    """(outbound, inbound, E5 errors); a missing directory means no wiring at all."""
    outbound: dict[str, dict] = {}
    inbound: dict[str, dict] = {}
    errors: list[str] = []
    if directory is None or not directory.is_dir():
        return outbound, inbound, errors
    for path in sorted(directory.rglob("*.y*ml")):
        side = path.parent.name if path.parent.parent == directory else None
        if side not in ("outbound", "inbound"):
            errors.append(f"wiring {path.relative_to(directory)}: sits outside outbound/ or inbound/ (0010 E5)")
            continue
        if path.name.count(".") > 1:
            continue  # content files such as `welcome.mail.yaml` belong to other proposals
        doc = yaml.safe_load(path.read_text()) or {}
        system = str(doc.get("system") or path.stem)
        target = outbound if side == "outbound" else inbound
        if system in target:
            errors.append(f"wiring {side}/{path.name}: a second {side} file for {system} (0010 E5)")
            continue
        target[system] = doc
    return outbound, inbound, errors


def wiring_dir(model_dir: Path) -> Path | None:
    for candidate in (model_dir / "external-systems", model_dir.parent / "external-systems"):
        if candidate.is_dir():
            return candidate
    return None


def active(model: Model) -> bool:
    return bool(model.outbound or model.inbound or model.external_systems)


def _env_errors(where: str, name) -> list[str]:
    if name is None:
        return [f"{where}: env is missing"]
    text = str(name)
    if "=" in text or len(text) > 40 or _SECRETISH.search(text) or not _ENV_NAME.match(text):
        return [f"{where}: env holds {text[:6]}..., which looks like a value, not an env var name (0010 E3)"]
    return []


def _command(model: Model, ref: dict) -> Command | None:
    aggregate = model.aggregate(str(ref.get("boundedContext")), str(ref.get("aggregate")))
    if aggregate is None:
        return None
    return next((c for c in aggregate.commands if c.name == ref.get("name")), None)


def _is_query(model: Model, ref: dict) -> bool:
    context = next((c for c in model.bounded_contexts if c.name == ref.get("boundedContext")), None)
    return context is not None and any(q.name == ref.get("name") for q in context.queries)


def _context_entries(source: str) -> list[tuple[str, dict]]:
    node = parse(source)
    if node.get("t") != "ctx":
        raise FeelError("the payload must be a FEEL context { field: expression }")
    return node["entries"]


def handler_call(model: Model, handler: EventHandler, effect) -> str | None:
    """The capability an external-call side effect runs: the system's only call, else the one
    whose name its rule text spells out."""
    calls = (model.outbound.get(effect.external_system) or {}).get("calls") or {}
    if len(calls) == 1:
        return next(iter(calls))
    named = [c for c in calls if c in effect.rule or c.replace("-", " ") in effect.rule]
    return named[0] if len(named) == 1 else None


def validate(model: Model) -> list[str]:
    errors: list[str] = []
    systems = {s.name: s for s in model.external_systems}
    for side, wiring in (("outbound", model.outbound), ("inbound", model.inbound)):
        for name, doc in wiring.items():
            where = f"{side}/{name}.yaml"
            system = systems.get(name)
            if system is None:
                errors.append(f"{where}: {name} is not an external-system of the catalog (0010 E1)")
                continue
            if system.direction not in (side, "bidirectional"):
                errors.append(f"{where}: {name} is {system.direction}, so it has no {side} side (0010 E1)")
            if side == "outbound":
                auth = doc.get("auth") or "none"
                if isinstance(auth, dict):
                    if auth.get("kind") not in ("bearer", "basic", "header"):
                        errors.append(f"{where}: auth kind {auth.get('kind')} is not bearer, basic or header")
                    errors += _env_errors(f"{where} auth", auth.get("env"))
                    if auth.get("kind") == "header" and not auth.get("header"):
                        errors.append(f"{where}: auth kind header needs header:")
                base = str(doc.get("base-url") or "")
                if not (base.startswith(("http://", "https://")) or _BASE_ENV.match(base)):
                    errors.append(f"{where}: base-url must be an absolute URL or ${{ENV_NAME}}")
                for capability, call in (doc.get("calls") or {}).items():
                    if capability not in system.capabilities:
                        errors.append(f"{where}: {capability} is no capability of {name} (0010 E2)")
                    for field, spec in ((call or {}).get("body") or {}).items():
                        if not isinstance(spec, dict) or ("from" in spec) == ("value" in spec):
                            errors.append(f"{where} {capability}: body field {field} needs from or value")
                            continue
                        if "from" in spec:
                            try:
                                parse(str(spec["from"]))
                            except FeelError as error:
                                errors.append(f"{where} {capability}: body field {field}: {error}")
            else:
                for route_name, route in (doc.get("routes") or {}).items():
                    at = f"{where} route {route_name}"
                    if route.get("capability") not in system.capabilities:
                        errors.append(f"{at}: capability {route.get('capability')} is none of {name} (0010 E2)")
                    token = route.get("token") or {}
                    if token.get("kind") not in ("hmac", "bearer"):
                        errors.append(f"{at}: token kind must be hmac or bearer")
                    errors += _env_errors(f"{at} token", token.get("env"))
                    if token.get("kind") == "hmac" and not token.get("header"):
                        errors.append(f"{at}: an hmac token needs header:")
                    if not str(route.get("path") or "").startswith(f"/hooks/{name}/"):
                        errors.append(f"{at}: the path must sit under /hooks/{name}/")
                    ref = route.get("command") or {}
                    if _is_query(model, ref):
                        errors.append(f"{at}: {ref.get('name')} is a query, not a command (0010 E6)")
                        continue
                    command = _command(model, ref)
                    if command is None:
                        errors.append(f"{at}: {ref.get('name')} is no command of the model (0010 E4)")
                        continue
                    try:
                        entries = _context_entries(str(route.get("payload") or ""))
                    except FeelError as error:
                        errors.append(f"{at}: payload: {error} (0010 E4)")
                        continue
                    declared = {f.name for f in command.data}
                    given = {k for k, _ in entries}
                    for key in sorted(given - declared):
                        errors.append(f"{at}: payload produces {key}, which {command.name} does not declare (0010 E4)")
                    for field in command.data:
                        if field.required and field.name not in given:
                            errors.append(f"{at}: payload misses {field.name}, required by {command.name} (0010 E4)")
    for handler in model.event_handlers:
        for effect in handler.side_effects:
            if effect.type != "external-call":
                continue
            if effect.external_system not in model.outbound:
                continue  # an unwired system gets a stub (W1)
            if handler_call(model, handler, effect) is None:
                errors.append(f"event handler {handler.name}: cannot tell which call of "
                              f"{effect.external_system} its side effect makes")
    return errors


def warnings(model: Model) -> list[str]:
    out: list[str] = []
    for system in model.external_systems:
        calls = (model.outbound.get(system.name) or {}).get("calls") or {}
        routes = {r.get("capability") for r in ((model.inbound.get(system.name) or {}).get("routes") or {}).values()}
        for capability in system.capabilities:
            if capability not in calls and capability not in routes:
                out.append(f"{system.name}: {capability} has no call and no route, so it is a stub (0010 W1)")
        for capability, call in calls.items():
            if not (call or {}).get("retry"):
                out.append(f"{system.name}: {capability} has no retry, one attempt only (0010 W2)")
    for name, doc in model.inbound.items():
        for route_name, route in (doc.get("routes") or {}).items():
            if not (route.get("answer") or {}).get("idempotent"):
                out.append(f"{name}: route {route_name} answers idempotent: false (0010 W3)")
    return out


def _seconds(text) -> float:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(ms|s|m)?\s*", str(text or "0"))
    if not match:
        return 0.0
    value, unit = float(match.group(1)), match.group(2) or "s"
    return value / 1000 if unit == "ms" else value * 60 if unit == "m" else value


def _value_expr(spec: dict) -> str:
    if "value" in spec:
        return repr(spec["value"])
    expr = compile_to_python(parse(str(spec["from"])), lambda name: name)[0]
    kind = spec.get("type")
    caster = {"integer": "_as_int", "number": "_as_float", "string": "_as_str", "boolean": "_as_bool"}.get(kind)
    return f"{caster}({expr})" if caster else expr


def _call_function(system: str, doc: dict, capability: str, call: dict) -> list[str]:
    base = str(doc.get("base-url") or "")
    env_base = _BASE_ENV.match(base)
    base_expr = (f'_env({env_base.group(1)!r})' if env_base
                 else f'_env({(snake(system).upper() + "_BASE_URL")!r}) or {base!r}')
    auth = doc.get("auth") if isinstance(doc.get("auth"), dict) else {}
    retry = call.get("retry") or {}
    body = call.get("body") or {}
    fn = snake(capability)
    lines = [
        f"def {fn}(event: dict | None = None, command: dict | None = None) -> int:",
        f'    """{system} {capability}: {call.get("method", "POST")} {call.get("path", "/")}."""',
        "    event, command = event or {}, command or {}",
        "    body = {",
        *[f"        {k!r}: {_value_expr(v)}," for k, v in body.items()],
        "    }",
        f"    path = {call.get('path', '/')!r}.format(**{{**command, **event}})",
        "    return _send(",
        f"        {system!r}, {capability!r}, {str(call.get('method', 'POST')).upper()!r},",
        f"        ({base_expr}).rstrip('/') + path, body,",
        f"        auth={ {k: auth[k] for k in ('kind', 'env', 'header') if k in auth}!r},",
        f"        times={int(retry.get('times', 1))}, backoff={_seconds(retry.get('backoff'))!r},",
        "    )",
    ]
    return lines


RUNTIME = '''
# the call's causation id, sent as its Idempotency-Key (1001 M16): a call the handler makes again
# after a crash carries the same key, so the system sees it once
_CALL_KEY: contextvars.ContextVar = contextvars.ContextVar("call_key", default=None)


class NotWired(RuntimeError):
    """A catalog capability with no declared call (0010 W1)."""


class CallFailed(RuntimeError):
    """A call that did not succeed (1002 §16): transient only when the receiver could not be
    reached at all (refused, timed out, no DNS); any answer without 2xx counts."""

    def __init__(self, message: str, answered: bool) -> None:
        super().__init__(message)
        self.answered = answered
        self.transient = not answered


def _env(name: str) -> str:
    return os.environ.get(name, "")


def _as_int(value):
    return None if value is None else int(value)


def _as_float(value):
    return None if value is None else float(value)


def _as_str(value):
    return None if value is None else str(value)


def _as_bool(value):
    return None if value is None else bool(value)


def _headers(auth: dict) -> dict:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    kind = auth.get("kind")
    secret = _env(auth.get("env", "")) if kind else ""
    if kind and not secret:
        print(f"external call: {auth.get('env')} is not set, sending without credentials", flush=True)
    if kind == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    elif kind == "basic":
        headers["Authorization"] = "Basic " + base64.b64encode(secret.encode()).decode()
    elif kind == "header":
        headers[auth["header"]] = secret
    key = _CALL_KEY.get()
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def _send(system: str, capability: str, method: str, url: str, body: dict, auth: dict,
          times: int, backoff: float) -> int:
    """The HTTP request with the declared retry; every attempt is one structured log line."""
    data = json.dumps(body).encode()
    last, answered = "", False
    for attempt in range(1, max(times, 1) + 1):
        request = urllib.request.Request(url, data=data, method=method, headers=_headers(auth))
        status, line = 0, {"externalCall": f"{system}.{capability}", "attempt": attempt}
        try:
            with urllib.request.urlopen(request, timeout=OUTBOUND_TIMEOUT_MS / 1000) as response:
                status, answer = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, answer = error.code, error.read()
        except (urllib.error.URLError, OSError) as error:
            last = str(error)
        if status:
            answered = True
            _log(line | {"status": status, "answer": answer.decode("utf-8", "replace")})
        else:
            _log(line | {"status": 0, "error": last})
        if 200 <= status < 300:
            return status
        if status:
            last = f"HTTP {status}"
        if attempt < times:
            time.sleep(backoff * attempt)
    raise CallFailed(f"{system}.{capability} failed after {max(times, 1)} attempt(s): {last}", answered)


def _log(line: dict) -> None:
    print(json.dumps(line), flush=True)


def run_effects(handler: str, effects: list, event: dict, key=None) -> None:
    """Each effect's call, under the key `key(index)` (the call's causation id); a failed call is
    retried by the handler, then raised for the subscription's failure rule, never swallowed."""
    for index, effect in enumerate(effects):
        token = _CALL_KEY.set(None if key is None else key(index))
        try:
            _effect_rounds(handler, effect, event)
        finally:
            _CALL_KEY.reset(token)


def _effect_rounds(handler: str, effect, event: dict) -> None:
    answered = False
    for round_ in range(1, HANDLER_ROUNDS + 1):
        try:
            effect(event=event)
            return
        except NotWired as error:
            _log({"handler": handler, "error": str(error)})
            return
        except CallFailed as error:
            _log({"handler": handler, "round": round_, "of": HANDLER_ROUNDS, "error": str(error)})
            answered = answered or error.answered
            if round_ == HANDLER_ROUNDS:
                raise CallFailed(str(error), answered) from error
            time.sleep(1.0)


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
    return hmac.compare_digest(given.strip().lower(), expected)


def fingerprint(path: str, raw: bytes) -> str:
    return hashlib.sha256(path.encode() + b"\\n" + raw).hexdigest()
'''


def module_source(model: Model) -> str:
    """`shared/external.py`: Django-free and store-free, shared by both targets."""
    lines = [
        '"""External systems (proposal 0010): typed outbound calls, stubs for unwired',
        "capabilities, the event handlers that make the calls after the commit, and the inbound",
        'routes. Generated from the model and its wiring files; do not edit."""',
        "",
        "from __future__ import annotations",
        "",
        "import base64",
        "import contextvars",
        "import hashlib",
        "import hmac",
        "import json",
        "import os",
        "import time",
        "import urllib.error",
        "import urllib.request",
        "",
        f"HANDLER_ROUNDS = {HANDLER_ROUNDS}",
        "OUTBOUND_TIMEOUT_MS = 10_000",
    ]
    lines += RUNTIME.split("\n")
    for system in model.external_systems:
        doc = model.outbound.get(system.name) or {}
        calls = doc.get("calls") or {}
        routes = {r.get("capability") for r in ((model.inbound.get(system.name) or {}).get("routes") or {}).values()}
        lines += ["", f"# --- {system.name} ({system.direction}) " + "-" * max(4, 70 - len(system.name))]
        for capability in system.capabilities:
            if capability in calls:
                lines += ["", ""] + _call_function(system.name, doc, capability, calls[capability] or {})
            elif capability not in routes:
                lines += [
                    "",
                    "",
                    f"def {snake(capability)}(event: dict | None = None, command: dict | None = None) -> int:",
                    f'    raise NotWired("{system.name}.{capability} is not wired: declare a call in '
                    f'external-systems/outbound/{system.name}.yaml")',
                ]
    lines += ["", "", "HANDLERS = ["]
    for handler in model.event_handlers:
        effects = []
        for effect in handler.side_effects:
            if effect.type != "external-call" or effect.external_system is None:
                continue
            capability = handler_call(model, handler, effect)
            if capability is None:
                system = next((s for s in model.external_systems if s.name == effect.external_system), None)
                capability = system.capabilities[0] if system and system.capabilities else None
            if capability is not None:
                effects.append(snake(capability))
        if not effects:
            continue
        lines += [
            "    {",
            f'        "name": {handler.name!r},',
            f'        "delivery": {handler.delivery!r},',
            f'        "events": {sorted({h.event for h in handler.handles})!r},',
            f'        "run": lambda name, data, key=None: run_effects({handler.name!r}, [{", ".join(effects)}], data, key),',
            "    },",
        ]
    lines += ["]", "", "ROUTES = ["]
    for system, doc in model.inbound.items():
        for route_name, route in (doc.get("routes") or {}).items():
            entries = _context_entries(str(route.get("payload")))
            mapped = ", ".join(
                f"{k!r}: " + compile_to_python(v, lambda name: f"body.get({name!r})")[0] for k, v in entries
            )
            token = route.get("token") or {}
            answer = route.get("answer") or {}
            lines += [
                "    {",
                f'        "name": {route_name!r},',
                f'        "system": {system!r},',
                f'        "capability": {route.get("capability")!r},',
                f'        "path": {str(route.get("path")).lstrip("/")!r},',
                f'        "token": {{"kind": {token.get("kind")!r}, "env": {token.get("env")!r}, '
                f'"header": {token.get("header", "Authorization")!r}}},',
                f'        "payload": lambda body: {{{mapped}}},',
                f'        "command": {route["command"]["name"]!r},',
                f'        "identity": {_route_identity(model, route["command"])!r},',
                f'        "status": {int(answer.get("status", 200))},',
                f'        "idempotent": {bool(answer.get("idempotent"))!r},',
                "    },",
            ]
    lines.append("]")
    return "\n".join(lines) + "\n"


def _route_identity(model: Model, command: dict) -> str:
    aggregate = model.aggregate(str(command.get("boundedContext")), str(command.get("aggregate")))
    return aggregate.identity_field if aggregate else "id"


def env_names(model: Model) -> list[str]:
    names: list[str] = []
    for system, doc in model.outbound.items():
        base = _BASE_ENV.match(str(doc.get("base-url") or ""))
        names.append(base.group(1) if base else snake(system).upper() + "_BASE_URL")
        auth = doc.get("auth")
        if isinstance(auth, dict) and auth.get("env"):
            names.append(str(auth["env"]))
    for doc in model.inbound.values():
        for route in (doc.get("routes") or {}).values():
            env = (route.get("token") or {}).get("env")
            if env:
                names.append(str(env))
    return list(dict.fromkeys(names))


def route_commands(model: Model) -> list[Command]:
    seen: dict[str, Command] = {}
    for doc in model.inbound.values():
        for route in (doc.get("routes") or {}).values():
            command = _command(model, route.get("command") or {})
            if command is not None:
                seen.setdefault(command.name, command)
    return list(seen.values())


def handler_names(model: Model) -> list[str]:
    return [h.name for h in model.event_handlers
            if any(e.type == "external-call" and e.external_system for e in h.side_effects)]


def catalog(model: Model) -> list[dict]:
    out = []
    for system in model.external_systems:
        calls = (model.outbound.get(system.name) or {}).get("calls") or {}
        routes = {r.get("capability"): r for r in ((model.inbound.get(system.name) or {}).get("routes") or {}).values()}
        capabilities = []
        for capability in system.capabilities:
            if capability in calls:
                call = calls[capability] or {}
                capabilities.append({"name": capability, "wired": "call",
                                     "method": str(call.get("method", "POST")).upper(), "path": call.get("path")})
            elif capability in routes:
                capabilities.append({"name": capability, "wired": "route", "method": "POST",
                                     "path": routes[capability].get("path")})
            else:
                capabilities.append({"name": capability, "wired": "stub"})
        out.append({"name": system.name, "direction": system.direction, "category": system.category,
                    "capabilities": capabilities})
    return out


HOOKS = '''"""Inbound routes of external systems (proposal 0010): the token is checked first, the
payload mapping builds one command, and the aggregate decides. The outside never writes an event."""

from __future__ import annotations

import json

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from shared import external
from shared.errors import DomainViolation
from shared.runtime import get_app
from shared.workers import remember, seen

DISPATCH = {
%(dispatch)s
}


def _view(route: dict):
    @csrf_exempt
    @require_http_methods(["POST"])
    def view(request):
        token = route["token"]
        if not external.signature_ok(token["kind"], token["env"], request.headers.get(token["header"]), request.body):
            return JsonResponse({"error": "UNAUTHORIZED", "message": "bad or missing token",
                                 "details": {"errorCode": "UNAUTHORIZED"}}, status=401)
        try:
            body = json.loads(request.body.decode() or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            body = None
        if not isinstance(body, dict):
            return JsonResponse({"error": "INVALID_INPUT", "message": "the body must be a JSON object",
                                 "details": {"errorCode": "INVALID_INPUT"}}, status=400)
        fingerprint = external.fingerprint(route["path"], request.body)
        if route["idempotent"]:
            answer = seen(fingerprint)
            if answer is not None:
                return JsonResponse(answer, status=route["status"])
        try:
            data = route["payload"](body)
            result = DISPATCH[route["command"]](get_app(), data)
        except DomainViolation as error:
            return JsonResponse({"error": "CONFLICT", "message": str(error), "details": error.details()}, status=409)
        except (TypeError, ValueError) as error:
            return JsonResponse({"error": "INVALID_INPUT", "message": str(error), "details": {"errorCode": "INVALID_INPUT"}},
                                status=400)
        # a mutate answers like its HTTP route: the id of the aggregate it changed
        answer = {"id": result if isinstance(result, str) else str(data.get(route["identity"], ""))}
        if route["idempotent"]:
            remember(fingerprint, answer)
        return JsonResponse(answer, status=route["status"])

    view.__name__ = route["name"].replace("-", "_")
    return view


VIEWS = {route["path"]: _view(route) for route in external.ROUTES}
'''
