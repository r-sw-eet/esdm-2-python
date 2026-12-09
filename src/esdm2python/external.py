"""Proposal 0010: external systems, generator side.

Reads the wiring files (`external-systems/outbound/*.yaml`, `external-systems/inbound/*.yaml`), validates
them against the catalog and renders `shared/external.py`: a copy of `runtime/external.py` with one function
per outbound call, a throwing stub per unwired capability, the event handlers and the inbound routes.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .feel import ANY, FeelError, Scope, Type, common_scope, compile_mapping, compile_predicate, compile_to_python, parse, \
    check, read, scope_of
from .model import Aggregate, Command, CommandRef, Event, ExternalSystem, Findings, Model, ModelError, read_yaml
from .names import snake
from .rules import CompiledRule, compiled_rules
from .runtime.values import same_kind

_SOURCE = (Path(__file__).resolve().parent / "runtime" / "external.py").read_text()
_SECRETISH = re.compile(r"^(sk|pk|rk|xkey|key|tok)[-_]|^[A-Za-z0-9+/]{32,}={0,2}$", re.IGNORECASE)
_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
_BASE_ENV = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")
_KEYS = {
    "outbound": ("system", "description", "base-url", "auth", "calls"),
    "auth": ("kind", "env", "header"),
    "call": ("description", "method", "path", "params", "body", "retry", "response"),
    "value": ("type", "from", "value"),
    "retry": ("times", "backoff"),
    "response": ("log",),
    "inbound": ("system", "description", "routes"),
    "route": ("description", "capability", "path", "token", "payload", "command", "answer"),
    "token": ("kind", "env", "header"),
    "command": ("boundedContext", "aggregate", "dynamicConsistencyBoundary", "name"),
    "answer": ("status", "idempotent"),
}
_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
_BODYLESS = ("GET", "HEAD")
_TYPES = ("string", "integer", "number", "boolean", "array", "object")


def _record(value) -> dict:
    return {str(key): item for key, item in value.items()} if isinstance(value, dict) else {}


# --- the files ---


def load_wiring(model_dir: Path, explicit: Path | None, model: Model) -> None:
    """Reads `<model>/external-systems` or the folder beside the model, unless one is given, into the model."""
    candidates = [explicit] if explicit is not None else [model_dir / "external-systems", model_dir.parent / "external-systems"]
    directory = next((c for c in candidates if c.is_dir()), None)
    if directory is None:
        if explicit is not None:
            raise ModelError(f'the wiring folder "{explicit}" does not exist')
        return
    for path in sorted(p for p in directory.rglob("*") if p.is_file() and p.suffix in (".yaml", ".yml")):
        relative = path.relative_to(directory)
        side = relative.parts[0]
        if len(relative.parts) != 2 or side not in ("outbound", "inbound"):
            model.findings.errors.append(f"0010 E5: wiring {relative} sits outside outbound/ or inbound/")
            continue
        if path.name.count(".") > 1:
            model.findings.warnings.append(f"0010 W6: wiring {relative}: not named <system>.yaml, the file is not read")
            continue
        documents = read_yaml(path.read_text(encoding="utf-8"), f"external-systems/{relative}")
        if len(documents) > 1:
            raise ModelError(f"external-systems/{relative}: the file has more than one document")
        doc = documents[0] if documents else {}
        system = str(doc.get("system") or path.stem)
        target = model.outbound if side == "outbound" else model.inbound
        if system in target:
            model.findings.errors.append(f"0010 E5: a second {side} file for {system}")
            continue
        target[system] = doc


# --- the plan ---


@dataclass(frozen=True)
class Value:
    """A value of a request: a FEEL expression or a literal."""

    name: str
    type: str
    node: dict | None
    literal: object = None


@dataclass(frozen=True)
class CallPlan:
    system: str
    capability: str
    method: str
    path: str
    params: list[Value]
    body: list[Value]
    times: int
    backoff: float
    log_response: bool


@dataclass
class SystemPlan:
    name: str
    base_url: str = ""
    base_env: str = ""
    auth: dict | None = None
    calls: list[CallPlan] = field(default_factory=list)
    stubs: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RoutePlan:
    name: str
    system: str
    capability: str
    path: str
    token: dict
    payload: dict[str, dict]
    aggregate: Aggregate
    command: Command
    status: int
    idempotent: bool


@dataclass(frozen=True)
class HandlerPlan:
    name: str
    delivery: str
    events: list[Event]
    calls: list[tuple[str, str]]
    constraints: list[CompiledRule]


@dataclass
class WiringPlan:
    systems: list[SystemPlan] = field(default_factory=list)
    routes: list[RoutePlan] = field(default_factory=list)
    handlers: list[HandlerPlan] = field(default_factory=list)
    env_names: list[str] = field(default_factory=list)


def _seconds(text) -> float | None:
    """Of `2s`, `500ms` or `1m`; None for anything else."""
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*(ms|s|m)?\s*", str("0" if text is None else text))
    if match is None:
        return None
    return float(match[1]) * {"ms": 0.001, "m": 60.0}.get(match[2], 1.0)


def _is_whole(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _told(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str) if isinstance(value, (dict, list, bool)) else str(value)


class _Wirer:
    def __init__(self, model: Model) -> None:
        self.model, self.found, self.plan = model, Findings(), WiringPlan()
        self.systems: dict[str, ExternalSystem] = {s.name: s for s in model.external_systems}

    def fail(self, code: str, where: str, message: str) -> None:
        self.found.errors.append(f"0010 {code}: {where}: {message}")

    def warn(self, code: str, where: str, message: str) -> None:
        self.found.warnings.append(f"0010 {code}: {where}: {message}")

    def record(self, where: str, raw, part: str) -> dict:
        """A mapping of the file; a key that nothing reads is an error."""
        out = _record(raw)
        if raw is not None and not isinstance(raw, dict):
            self.fail("E10", where, f"{_told(raw)} is no mapping")
        for key in [k for k in out if k not in _KEYS[part]]:
            self.fail("E10", where, f'unknown key "{key}"')
        return out

    def named(self, name: str) -> None:
        if name not in self.plan.env_names:
            self.plan.env_names.append(name)

    def env(self, where: str, name) -> str:
        if name is None:
            self.fail("E7", where, "env is missing")
            return ""
        text = str(name)
        if len(text) > 40 or _SECRETISH.search(text) or not _ENV_NAME.fullmatch(text):
            self.fail("E3", where, f"env holds {text[:6]}..., which looks like a value, not an env var name")
            return ""
        self.named(text)
        return text

    def system(self, side: str, name: str) -> ExternalSystem | None:
        """The system of a file, when the catalog has it and its direction allows the side."""
        where, system = f"{side}/{name}.yaml", self.systems.get(name)
        if system is None:
            self.fail("E1", where, f'"{name}" is not an external-system of the catalog')
        elif system.direction not in (side, "bidirectional"):
            self.fail("E1", where, f'"{name}" is {system.direction}, so it has no {side} side')
        return system

    def values(self, where: str, raw, scope: Scope) -> list[Value]:
        out = []
        for name, raw_spec in _record(raw).items():
            at = f"{where}.{name}"
            spec = self.record(at, raw_spec, "value")
            type_ = str(spec.get("type") or "string")
            if type_ not in _TYPES:
                self.fail("E7", at, f'the type "{type_}" is not known')
            if ("from" in spec) == ("value" in spec):
                self.fail("E8", at, "it needs either from or value")
                continue
            if "value" in spec:
                value = spec["value"]
                if value is not None and type_ in _TYPES and not same_kind(type_, value):
                    self.fail("E8", at, f'the value {json.dumps(value, default=str)} is not of the type "{type_}"')
                out.append(Value(name, type_, None, value))
                continue
            node, errors = read(str(spec["from"]), scope)
            for error in errors:
                self.fail("E8", at, error)
            if node is not None and not errors:
                out.append(Value(name, type_, node))
        return out

    # --- out ---

    def auth(self, where: str, raw) -> dict | None:
        if raw in (None, "none"):
            return None
        auth = self.record(where, raw, "auth")
        kind = str(auth.get("kind") or "")
        if kind not in ("bearer", "basic", "header"):
            self.fail("E7", where, f'the kind "{kind}" is not bearer, basic or header')
        if kind == "header" and auth.get("header") is None:
            self.fail("E7", where, "the kind header needs the name of the header")
        return {"kind": kind, "env": self.env(where, auth.get("env")), "header": str(auth.get("header") or "")}

    def outbound(self, name: str, raw: dict, scope_for: Callable[[str, str], Scope]) -> None:
        where, system = f"outbound/{name}.yaml", self.system("outbound", name)
        if system is None:
            return
        doc = self.record(where, raw, "outbound")
        base = str(doc.get("base-url") or "")
        variable = _BASE_ENV.fullmatch(base)
        if variable is None and not base.startswith(("http://", "https://")):
            self.fail("E7", where, f'the base-url "{base}" is neither an absolute URL nor ${{ENV_NAME}}')
        plan = SystemPlan(
            name, "" if variable else base, variable[1] if variable else re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_BASE_URL",
            self.auth(f"{where} auth", doc.get("auth")))
        self.named(plan.base_env)
        for capability, call in _record(doc.get("calls")).items():
            at = f"{where} {capability}"
            if capability not in system.capabilities:
                self.fail("E2", at, f'"{capability}" is no capability of "{name}"')
            plan.calls.append(self.call(at, name, capability, self.record(at, call, "call"), scope_for(name, capability)))
        self.plan.systems.append(plan)

    def call(self, at: str, system: str, capability: str, call: dict, scope: Scope) -> CallPlan:
        method = str(call.get("method") or "POST").upper()
        if method not in _METHODS:
            self.fail("E7", at, f'the method "{method}" is not known')
        path = str(call.get("path") or "/")
        if not path.startswith("/"):
            self.fail("E7", at, f'the path "{path}" does not begin with a slash')
        params = self.values(f"{at} params", call.get("params"), scope)
        given, holes = _record(call.get("params")), re.findall(r"\{([^{}]*)\}", path)
        for hole in dict.fromkeys(h for h in holes if h not in given):
            self.fail("E8", at, f'the path has the hole "{{{hole}}}" without an entry in params')
        for param in [p for p in given if p not in holes]:
            self.fail("E8", at, f'params has "{param}", the path has no such hole')
        body = self.values(f"{at} body", call.get("body"), scope)
        if body and method in _BODYLESS:
            self.fail("E7", at, f"{method} has no body")
        if call.get("retry") is None:
            self.warn("W2", at, "no retry, one attempt only")
        retry = self.record(f"{at} retry", call.get("retry"), "retry")
        times, backoff = retry.get("times", 1), _seconds(retry.get("backoff"))
        if not _is_whole(times) or times < 1:
            self.fail("E7", f"{at} retry", f'times is "{_told(times)}", not a whole number from 1')
            times = 1
        if backoff is None:
            self.fail("E7", f"{at} retry", f'the backoff "{retry["backoff"]}" is not like 500ms, 2s or 1m')
        logged = self.record(f"{at} response", call.get("response"), "response").get("log", False)
        if not isinstance(logged, bool):
            self.fail("E7", f"{at} response", f'log is "{_told(logged)}", not true or false')
        return CallPlan(system, capability, method, path, params, body, times, backoff or 0.0, logged is True)

    # --- in ---

    def route(self, name: str, capabilities: Iterable[str], route_name: str, raw) -> None:
        at = f"inbound/{name}.yaml {route_name}"
        route = self.record(at, raw, "route")
        capability = str(route.get("capability") or "")
        if capability not in capabilities:
            self.fail("E2", at, f'"{capability}" is no capability of "{name}"')
        token = self.record(f"{at} token", route.get("token"), "token")
        kind = str(token.get("kind") or "")
        if kind not in ("hmac", "bearer"):
            self.fail("E7", at, f'the token kind "{kind}" is not hmac or bearer')
        env = self.env(f"{at} token", token.get("env"))
        if kind == "hmac" and token.get("header") is None:
            self.fail("E7", at, "an hmac token needs the name of its header")
        path = str(route.get("path") or "")
        if not path.startswith(f"/hooks/{name}/"):
            self.fail("E7", at, f'the path "{path}" does not sit under /hooks/{name}/')
        answer = self.record(f"{at} answer", route.get("answer"), "answer")
        status, idempotent = answer.get("status", 200), answer.get("idempotent", False)
        if not _is_whole(status) or not 200 <= status <= 299:
            self.fail("E7", at, f'the answer status "{_told(status)}" is not from 200 to 299')
            status = 200
        if not isinstance(idempotent, bool):
            self.fail("E7", at, f'idempotent is "{_told(idempotent)}", not true or false')
        if idempotent is not True:
            self.warn("W3", at, "it answers idempotent: false, so a repeated call sends the command again")
        target = self.target(at, route.get("command"))
        payload = None if target is None else self.payload(at, str(route.get("payload") or ""), target[1])
        if target is not None and payload is not None:
            self.plan.routes.append(RoutePlan(
                route_name, name, capability, path,
                {"kind": kind, "env": env, "header": str(token.get("header") or "Authorization")},
                payload, *target, status, idempotent is True))

    def target(self, at: str, raw) -> tuple[Aggregate, Command] | None:
        ref = self.record(f"{at} command", raw, "command")
        context, name = str(ref.get("boundedContext") or ""), str(ref.get("name") or "")
        if any(c.name == context and any(q.name == name for q in c.queries) for c in self.model.bounded_contexts):
            self.fail("E6", at, f'"{name}" is a query, not a command')
            return None
        boundary = ref.get("dynamicConsistencyBoundary")
        found = self.model.command(CommandRef(context, str(ref.get("aggregate") or context), name,
                                              None if boundary is None else str(boundary)))
        if found is None:
            self.fail("E4", at, f'"{name}" is no command of the model')
        return found

    def payload(self, at: str, source: str, command: Command) -> dict[str, dict] | None:
        types = scope_of(command.data)
        try:
            node = parse(source, contexts=True)
            if node["t"] != "ctx":
                raise FeelError("not a FEEL context literal")
        except FeelError as error:
            self.fail("E4", at, f"payload: {error}")
            return None
        entries = dict(node["entries"])
        for key, value in entries.items():
            if not command.data.has(key):
                self.fail("E4", at, f'the payload has "{key}", which "{command.name}" does not declare')
            # The body of a foreign system has no schema, so every name of it is open.
            for message in check(value, {"*": ANY}, types.get(key, "value")):
                self.fail("E4", at, f"payload {key}: {message}")
        for declared in command.data:
            if declared.required and not declared.has_default and declared.name not in entries:
                self.fail("E4", at, f'the payload misses "{declared.name}", which "{command.name}" requires')
        return entries

    # --- handlers ---

    def effect_call(self, where: str, system: str, rule: str) -> str | None:
        """What an external-call side effect runs: the only call of the system, else the one its rule names."""
        declared = self.systems.get(system)
        if declared is None:
            self.fail("E9", where, f'"{system}" is not an external-system of the catalog')
            return None
        calls = list(_record(_record(self.model.outbound.get(system)).get("calls"))) or list(declared.capabilities)
        named = calls if len(calls) == 1 else [c for c in calls if c in rule or c.replace("-", " ") in rule]
        if len(named) == 1:
            return named[0]
        self.fail("E9", where, f'its rule does not tell which call of "{system}" it makes')
        return None

    def handlers(self) -> dict[tuple[str, str], Scope]:
        """The handlers, and per call the event fields that every handler making it has."""
        uses: dict[tuple[str, str], list[Scope]] = {}
        for handler in self.model.event_handlers:
            where, events, calls = f'event handler "{handler.name}"', [], []
            for ref in handler.handles:
                event = self.model.event(ref)
                if event is None:
                    self.fail("E9", where, f'the event "{ref.event}" does not exist')
                else:
                    events.append(event)
            scopes = [scope_of(event.data) for event in events]
            for effect in handler.side_effects:
                if effect.type != "external-call":
                    self.warn("W4", where, f'the side effect "{effect.rule}" of type other is not compiled')
                    continue
                capability = self.effect_call(where, effect.external_system, effect.rule)
                if capability is not None:
                    calls.append((effect.external_system, capability))
                    uses.setdefault(calls[-1], []).append(common_scope(scopes))
            rules = compiled_rules(where, "constraint", handler.constraints, scopes)
            self.found.add(rules)
            if calls:
                self.plan.handlers.append(HandlerPlan(handler.name, handler.delivery, events, calls, rules.rules))
        return {call: {"event": Type("object", of=common_scope(scopes))} for call, scopes in uses.items()}

    def run(self) -> None:
        scopes = self.handlers()

        def scope_for(system: str, capability: str) -> Scope:
            if (system, capability) in scopes:
                return scopes[system, capability]
            self.warn("W5", f"outbound/{system}.yaml {capability}", "no event handler makes this call")
            return {"event": ANY, "command": ANY}

        for name, doc in self.model.outbound.items():
            self.outbound(name, doc, scope_for)
        for name, doc in self.model.inbound.items():
            system = self.system("inbound", name)
            if system is not None:
                for route_name, route in _record(self.record(f"inbound/{name}.yaml", doc, "inbound").get("routes")).items():
                    self.route(name, system.capabilities, route_name, route)
        for system in self.model.external_systems:
            planned = next((s for s in self.plan.systems if s.name == system.name), None)
            wired = {c.capability for c in planned.calls} if planned is not None else set()
            wired |= {r.capability for r in self.plan.routes if r.system == system.name}
            stubs = [c for c in system.capabilities if c not in wired]
            for capability in stubs:
                self.warn("W1", f'external system "{system.name}"', f'"{capability}" has no call and no route, so it is a stub')
            if planned is not None:
                planned.stubs = stubs
            elif stubs and system.direction != "inbound":
                self.plan.systems.append(SystemPlan(system.name, stubs=stubs))


def plan(model: Model) -> tuple[WiringPlan, Findings]:
    wirer = _Wirer(model)
    wirer.run()
    return wirer.plan, wirer.found


def active(model: Model) -> bool:
    found = plan(model)[0]
    return bool(found.systems or found.routes or found.handlers)


# --- emission ---


def call_name(found: WiringPlan, system: str, capability: str) -> str:
    """The function of a call: its capability, with the system in front when two systems share it."""
    shared = any(s.name != system and capability in [*(c.capability for c in s.calls), *s.stubs] for s in found.systems)
    return snake(f"{system}-{capability}" if shared else capability)


def _value(value: Value) -> str:
    if value.node is None:
        return repr(value.literal)
    expression = compile_to_python(value.node, lambda name: name)
    return f"as_{value.type}({expression})" if value.type in ("string", "integer", "number", "boolean") else expression


def _call_function(found: WiringPlan, system: SystemPlan, call: CallPlan) -> list[str]:
    declared = [repr(system.name), repr(call.capability), repr(call.method), repr(call.path), repr(system.base_env)]
    if system.base_url:
        declared.append(f"base_url={system.base_url!r}")
    if system.auth is not None:
        declared.append(f"auth={system.auth!r}")
    declared += [f"times={call.times}", f"backoff={call.backoff!r}", *(["log_response=True"] if call.log_response else [])]
    body = ["        None,"] if call.method in _BODYLESS else [
        "        {", *(f"            {v.name!r}: {_value(v)}," for v in call.body), "        },"]
    return [
        "",
        "",
        f"def {call_name(found, system.name, call.capability)}"
        "(event: dict | None = None, command: dict | None = None, key: str | None = None) -> int:",
        f'    """{system.name} {call.capability}: {call.method} {call.path}."""',
        "    event, command = event or {}, command or {}",
        "    return send(",
        f"        Call({', '.join(declared)}),",
        "        {" + ", ".join(f"{v.name!r}: {_value(v)}" for v in call.params) + "},",
        *body,
        "        key,",
        "    )",
    ]


def _identity(route: RoutePlan) -> str:
    return "id" if route.aggregate.free else route.aggregate.identity_field


def module_source(model: Model) -> str:
    """`shared/external.py`: Django-free and store-free, shared by both targets."""
    found = plan(model)[0]
    lines: list[str] = []
    for system in found.systems:
        for call in system.calls:
            lines += _call_function(found, system, call)
        for stub in system.stubs:
            lines += [
                "",
                "",
                f"def {call_name(found, system.name, stub)}"
                "(event: dict | None = None, command: dict | None = None, key: str | None = None) -> int:",
                f'    raise NotWired("{system.name}.{stub} is not wired: declare a call in '
                f'external-systems/outbound/{system.name}.yaml")',
            ]
    lines += ["", "", "HANDLERS: list[dict] = ["]
    for handler in found.handlers:
        tests = [f"            ({rule.name!r}, lambda event: {compile_predicate(rule.node, lambda name: f'event.get({name!r})')}),"
                 for rule in handler.constraints]
        lines += [
            "    {",
            f'        "name": {handler.name!r},',
            f'        "delivery": {handler.delivery!r},',
            f'        "events": {sorted({event.type for event in handler.events})!r},',
            *(['        "constraints": [', *tests, "        ],"] if tests else ['        "constraints": [],']),
            f'        "effects": [{", ".join(call_name(found, *call) for call in handler.calls)}],',
            "    },",
        ]
    lines += ["]", "", "ROUTES: list[dict] = ["]
    for route in found.routes:
        fields = {f.name: f for f in route.command.data}
        mapped = compile_mapping(route.payload.items(), fields, lambda name: f"feel.path(body, {name!r})")
        lines += [
            "    {",
            f'        "name": {route.name!r},',
            f'        "system": {route.system!r},',
            f'        "capability": {route.capability!r},',
            f'        "path": {route.path.lstrip("/")!r},',
            f'        "token": {route.token!r},',
            f'        "payload": lambda body: {mapped},',
            f'        "command": {route.command.name!r},',
            f'        "context": {route.command.bounded_context!r},',
            f'        "identity": {_identity(route)!r},',
            f'        "status": {route.status},',
            f'        "idempotent": {route.idempotent!r},',
            "    },",
        ]
    return _SOURCE + "\n".join([*lines, "]"]) + "\n"


def env_names(model: Model) -> list[str]:
    return plan(model)[0].env_names


def route_commands(model: Model) -> list[Command]:
    seen = {(r.command.bounded_context, r.command.name): r.command for r in plan(model)[0].routes}
    return list(seen.values())


def handler_names(model: Model) -> list[str]:
    return [handler.name for handler in plan(model)[0].handlers]


def catalog(model: Model) -> list[dict]:
    """1003 section 2: per system what each capability is wired to, so a reader sees every door the domain has."""
    found, out = plan(model)[0], []
    for system in model.external_systems:
        calls = {c.capability: c for s in found.systems if s.name == system.name for c in s.calls}
        routes = [r for r in found.routes if r.system == system.name]
        capabilities: list[dict] = []
        for name in system.capabilities:
            call, route = calls.get(name), next((r for r in routes if r.capability == name), None)
            if call is not None:
                capabilities.append({"name": name, "wired": "call", "method": call.method, "path": call.path})
            elif route is not None:
                capabilities.append({"name": name, "wired": "route", "method": "POST", "path": route.path})
            else:
                capabilities.append({"name": name, "wired": "stub"})
        out.append({"name": system.name, "direction": system.direction, "category": system.category, "capabilities": capabilities,
                    "routes": [{"capability": r.capability, "path": r.path, "command": r.command.name} for r in routes]})
    return out


HOOKS = '''"""Inbound routes of external systems (proposal 0010): the token is checked first, the
payload mapping builds one command, and the aggregate decides. The outside never writes an event."""

from __future__ import annotations

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from shared import external, inputs, reaction
from shared.errors import unauthorized
from shared.runtime import get_app
from shared.workers import remember, seen

DISPATCH = {
%(dispatch)s
}


def _view(route: dict):
    @csrf_exempt
    @require_http_methods(["POST"])
    def view(request):
        token, raw = route["token"], inputs.raw_body(request.environ)
        if not external.signature_ok(token["kind"], token["env"], request.headers.get(token["header"]), raw):
            raise unauthorized()
        body = inputs.parse_body(raw)
        send = DISPATCH[route["context"], route["command"]]
        if not route["idempotent"]:
            return JsonResponse({route["identity"]: send(get_app(), route["payload"](body))}, status=route["status"])
        fingerprint = external.fingerprint(route["path"], raw)
        answer = seen(fingerprint)
        if answer is None:
            # named like a command of a reaction: a repeat whose answer was not kept finds its own events
            with reaction.caused_by(external.inbound_causation(fingerprint)):
                answer = {route["identity"]: send(get_app(), route["payload"](body))}
            remember(fingerprint, answer)
        return JsonResponse(answer, status=route["status"])

    view.__name__ = route["name"].replace("-", "_")
    return view


VIEWS = {route["path"]: _view(route) for route in external.ROUTES}
'''
