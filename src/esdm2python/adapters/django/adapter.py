"""The Django adapter: one app, two event stores.

Turns a `Model` into a runnable Django app (CQRS, event sourcing, an api and a worker
role of one image). The write side folds pure aggregate state and runs pure deciders
over the event store port `shared/store.py` (M1 of proposal 1001); the read side,
cursors, statuses and process-manager instances live in MongoDB on both targets. Only
the store port, its compose service and its settings differ per target (`stores.py`).
"""

from __future__ import annotations

import json

from ...feel import RUNTIME_SOURCE as FEEL_SOURCE
from ...feel import compile_mapping, compile_predicate, compile_to_python
from ...inputs import RUNTIME_SOURCE as INPUTS_SOURCE
from ...queries import MONGO_SOURCE, ROWS_SOURCE
from ...inputs import object_schema
from ...lifecycle import Lifecycle
from ...model import Aggregate, BoundedContext, Command, Event, Feature, Field, Model, ReadModel, known
from ...value_rules import RUNTIME_SOURCE as VALUES_SOURCE
from ...value_rules import value_rules
from ...names import camel, snake, studly, upper_const
from ...project import GeneratedProject
from ... import boundaries as b0007
from ...catalog import catalog_json
from ... import external as x0010
from ... import policies as r0005
from ... import process_managers as p0006
from ... import queries as q0008
from ... import servers
from ... import subscriptions as s0000
from ... import rules
from ... import wave_tests
from . import modules, roles, stores
from . import templates as t
from .types import default_literal, is_open, py_type


SERVER_README = [
    "## Web server",
    "",
    "The image serves `config.wsgi:application` on port 8000 with `config.production`",
    "(DEBUG off, `ALLOWED_HOSTS` from the environment). `serve.sh` starts the server picked",
    "by the generator option `server`: gunicorn (gthread; `WEB_CONCURRENCY`, `GUNICORN_THREADS`)",
    "or granian (WSGI; `GRANIAN_WORKERS`, `GRANIAN_BLOCKING_THREADS`). Subscriptions run in",
    "the worker role only, never inside a web worker.",
    "",
]


def _file(lines: list[str]) -> str:
    return "\n".join(lines) + "\n"


def _py_literal(value: object) -> str:
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, str):
        return json.dumps(value)
    if value is None:
        return "None"
    return repr(value)


class DjangoAppAdapter:
    """The app every target emits; a subclass names its event store (`stores.STORES`)."""

    store: dict = {}

    def name(self) -> str:
        return self.store["name"]

    def description(self) -> str:
        return self.store["description"]

    def slug(self) -> str:
        return self.store["slug"]

    def _app_class(self, model: Model) -> str:
        return studly(model.domain) + "App"

    def _apps(self, context: BoundedContext) -> str:
        return _file([
            "from django.apps import AppConfig",
            "",
            "",
            f"class {studly(context.name)}Config(AppConfig):",
            '    default_auto_field = "django.db.models.BigAutoField"',
            f'    name = "{context.name}"',
        ])

    def _judged(self, agg: Aggregate, cmd: Command) -> bool:
        """Whether a FEEL boundary judges the writes of the command (0007)."""
        return any(b0007.judges(found, agg, cmd) for found in self._boundaries)

    def _run_name(self, cmd: Command) -> str:
        """The method of a command; two contexts may name theirs alike."""
        alike = [c for a in self._model.aggregates() for c in a.commands if c.name == cmd.name]
        return "run_" + snake(cmd.name if len(alike) == 1 else f"{cmd.bounded_context}-{cmd.aggregate}-{cmd.name}")

    def _command_view(self, agg: Aggregate, cmd: Command) -> list[str]:
        fn = snake(cmd.name)
        return [
            "@csrf_exempt",
            '@require_http_methods(["POST"])',
            f"def {fn}(request):",
            f'    return JsonResponse({{"{self._payload_key(agg.identity_field)}": '
            f"get_app().{self._run_name(cmd)}(inputs.parse_body(inputs.raw_body(request.environ)), door=True)}})",
        ]

    def _config_urls(self, model: Model) -> str:
        shared = "from shared import health, hooks" if x0010.plan(model)[0].routes else "from shared import health"
        lines = ["from django.conf import settings", "from django.urls import include, path", "", shared, "", "urlpatterns = ["]
        for context in model.bounded_contexts:
            if context.aggregates or context.queries:
                lines.append(f'    path("{context.name}/", include("{context.name}.urls")),')
        lines += [
            '    path("health", health.health),',
            '    path("health/ready", health.health_ready),',
            '    path("health/subscriptions", health.health_subscriptions),',
        ]
        if self._has_inbound(model):
            lines.append("    *[path(route, view) for route, view in hooks.VIEWS.items()],")
        lines += ["]", "if settings.DEV_CONSOLE:", '    urlpatterns.append(path("_dev/", include("dev.urls")))']
        return _file(lines)

    def _env_names(self, model: Model) -> list[str]:
        return x0010.env_names(model)

    def _external_files(self, model: Model, project) -> None:
        if not x0010.active(model):
            return
        project.add("shared/external.py", x0010.module_source(model))
        if self._has_inbound(model):
            project.add("shared/hooks.py", self._hooks_module(model))

    def _guard(self, agg: Aggregate, cmd: Command) -> str | None:
        """The 0002 precondition of a command as FEEL source."""
        admit = agg.state_machine.admit_for(cmd.name) if agg.state_machine is not None and not cmd.is_create else None
        return admit.when or None if admit is not None else None

    def _handler_imports(self, model: Model) -> list[str]:
        if x0010.active(model):
            return ["from shared import external", "from shared.external import HANDLERS"]
        return ["external = None", "HANDLERS: list = []"]

    def _handler_names(self, model: Model) -> list[str]:
        return x0010.handler_names(model)

    def _has_inbound(self, model: Model) -> bool:
        return bool(x0010.plan(model)[0].routes)

    def _hooks_module(self, model: Model) -> str:
        dispatch = [
            f'    ("{cmd.bounded_context}", "{cmd.name}"): lambda app, data: app.{self._run_name(cmd)}(data, door=True),'
            for cmd in x0010.route_commands(model)
        ]
        return x0010.HOOKS % {"dispatch": "\n".join(dispatch)}

    def _path(self, context: str, name: str) -> str:
        return f"/{context}/{name}"

    def _rm_table(self, rm: ReadModel) -> str:
        return "rm_" + snake(rm.name)

    def _searched(self, context: BoundedContext, rm: ReadModel) -> dict | None:
        return q0008.searched(context.queries, rm)

    def _spec_const(self, query) -> str:
        return f"SPEC_{upper_const(query.name)}"

    def _urls(self, context: BoundedContext) -> str:
        lines = ["from django.urls import path", "", f"from {context.name} import views", "", "urlpatterns = ["]
        for aggregate in context.aggregates:
            for cmd in aggregate.commands:
                fn = snake(cmd.name)
                lines.append(f'    path("{cmd.name}", views.{fn}, name="{context.name}_{fn}"),')
        for query in context.queries:
            fn = snake(query.name)
            lines.append(f'    path("{query.name}", views.{fn}, name="{context.name}_{fn}"),')
        lines.append("]")
        return _file(lines)

    def _uses_query_runtime(self, model: Model) -> bool:
        return any(c.queries for c in model.bounded_contexts)

    def _worker_names(self, model: Model) -> list[str]:
        return [f"pm:{pm.name}" for pm in p0006.active(model)] + [f"handler:{h}" for h in self._handler_names(model)]

    @staticmethod
    def _inserted(event: Event, target: Field, key: str) -> str:
        """What an insert writes for a field the event declares: an absent optional one gives its own
        default, then the default of the target, then nothing. A present null is a value."""
        source = known(event.data.field(target.name))
        if source.required:
            return f'data.get("{key}")'
        if not source.has_default:
            source = target
        absent = default_literal(source) if source.has_default or target.required else "None"
        return f'data.get("{key}")' if absent == "None" else f'data.get("{key}", {absent})'

    # -- name derivations ------------------------------------------------------

    def _event_const(self, event: Event) -> str:
        return upper_const(event.name)

    def _state_class(self, agg: Aggregate) -> str:
        return studly(agg.name) + "State"

    def _subject_root(self, agg: Aggregate) -> str:
        return f"/{agg.name}"

    def _source(self, model: Model, options: dict) -> str:
        return str(options.get("source") or f"https://esdm-extensions.io/{model.domain}")

    def _payload_key(self, name: str) -> str:
        # the family envelope carries camelCase payload keys (wire compatibility)
        return camel(name)

    def _domain_refs(self, model: Model) -> dict[str, str]:
        contexts = [c.name for c in model.bounded_contexts if c.aggregates]
        if len(contexts) == 1:
            return {contexts[0]: "domain"}
        return {name: f"{snake(name)}_domain" for name in contexts}

    def _projection_refs(self, model: Model) -> dict[str, str]:
        contexts = [c.name for c in model.bounded_contexts if c.read_models]
        if len(contexts) == 1:
            return {contexts[0]: "projections"}
        return {name: f"{snake(name)}_projections" for name in contexts}

    @staticmethod
    def _module_import(context: str, module: str, ref: str) -> str:
        plain = f"from {context} import {module}"
        return plain if ref == module else f"{plain} as {ref}"

    # -- orchestration -----------------------------------------------------------

    def generate(self, model: Model, options: dict | None = None) -> GeneratedProject:
        options = options or {}
        self._model = model
        self._boundaries = b0007.plans(model)
        self._policies = r0005.plans(model)
        project = GeneratedProject()
        primary = next((c for c in model.bounded_contexts if c.aggregates), None)

        for context in model.bounded_contexts:
            project.add(f"{context.name}/__init__.py", "")
            project.add(f"{context.name}/apps.py", self._apps(context))
            if context.aggregates:
                project.add(f"{context.name}/domain.py", self._domain_index(context))
                project.add(f"{context.name}/aggregates/__init__.py", "")
                for aggregate in context.aggregates:
                    project.add(f"{context.name}/aggregates/{self._aggregate_module(aggregate)}.py", self._domain([aggregate]))
            if context.read_models:
                project.add(f"{context.name}/projections.py", self._projections(context))
                project.add(f"{context.name}/finders.py", self._finders(context))
            if context.aggregates or context.queries:
                project.add(f"{context.name}/urls.py", self._urls(context))
                project.add(f"{context.name}/views.py", self._views(context))

        if primary is not None:
            project.add(f"{primary.name}/application.py", self._application(model))
        if self._policies:
            project.add("policies.py", self._policies_module(model))

        project.add("config/__init__.py", "")
        project.add("config/settings.py", self._settings(model))
        project.add("config/urls.py", self._config_urls(model))
        project.add("config/wsgi.py", t.WSGI)

        processes = bool(p0006.active(model))
        workers = self._worker_names(model)
        has_workers = bool(workers) or self._has_inbound(model)
        project.add("shared/__init__.py", "")
        has_boundaries = bool(b0007.active(model))
        project.add("shared/errors.py", t.ERRORS + (b0007.ERRORS if has_boundaries else ""))
        if has_boundaries:
            project.add("shared/boundaries.py", b0007.module_source(model))
        project.add("shared/cors.py", t.CORS)
        project.add("shared/otel.py", t.OTEL.replace("__SERVICE__", model.domain))
        project.add("shared/inputs.py", INPUTS_SOURCE)
        project.add("shared/values.py", VALUES_SOURCE)
        project.add("shared/feel.py", FEEL_SOURCE)
        project.add("shared/events.py", stores.EVENTS.replace("%(source)s", self._source(model, options))
                    .replace("%(shapes)s", self._shapes(model)))
        project.add("shared/store.py", self.store["store_source"] + (self.store["guard_source"] if has_boundaries else ""))
        project.add("shared/write.py", t.WRITE + (t.WRITE_CHECKED if has_boundaries else ""))
        # the read API (1001 M13, M14) is in every app, also one whose model declares no query
        project.add("shared/mongo.py", MONGO_SOURCE)
        project.add("shared/rows.py", ROWS_SOURCE)
        project.add("shared/runtime.py", self._runtime(model, primary))
        project.add("shared/subscriptions.py", s0000.RUNTIME_SOURCE)
        project.add("shared/keyed.py", s0000.KEYED_SOURCE)
        project.add("shared/reaction.py", s0000.REACTION_SOURCE)
        project.add("shared/cursor.py", self._cursor_module(model))
        project.add("shared/readiness.py", self._readiness(model))
        project.add("shared/feed.py", roles.FEED)
        project.add("shared/app.py", self._app_module(processes))
        project.add("shared/health.py", roles.HEALTH)
        project.add("shared/query.py", q0008.RUNTIME_SOURCE)
        project.add("shared/management/__init__.py", "")
        project.add("shared/management/commands/__init__.py", "")
        project.add("shared/management/commands/worker.py", self._worker_command(model))
        project.add("shared/management/commands/boot.py", roles.BOOT_COMMAND)
        project.add("shared/management/commands/ops.py", roles.OPS_COMMAND)
        if processes:
            project.add("process_managers.py", p0006.definitions_source(model))
            project.add("shared/process_manager.py", p0006.CORE_SOURCE)
            project.add("shared/process_engine.py", p0006.ENGINE_SOURCE)
        self._external_files(model, project)
        if has_workers or processes:
            project.add("shared/workers.py", self._workers_module(model))

        project.add("dev/__init__.py", "")
        project.add("dev/views.py", self._dev_views(model))
        project.add("dev/urls.py", t.DEV_URLS)
        project.add("dev/catalog.json", catalog_json(model))
        project.add("dev/source.bpmn", str(options.get("bpmnSource") or ""))

        project.add("tests/__init__.py", "")
        wave_tests.emit(model, project)
        for feature in model.features:
            project.add(f"tests/test_{snake(feature.name)}.py", self._test(model, feature))

        project.add("manage.py", t.MANAGE)
        project.add("conftest.py", t.CONFTEST)
        project.add("pytest.ini", t.PYTEST_INI)
        server = servers.choose(options)
        project.add("requirements.txt", servers.requirements(roles.REQUIREMENTS + self.store["requirements"], server))
        project.add(".env.example", self._env_example())
        project.add("Dockerfile", servers.dockerfile(roles.DOCKERFILE, roles.START_SH))
        servers.add_files(project, server)
        project.add("start.sh", roles.START_SH)
        project.add("ops", roles.OPS_SH)
        project.add("compose.yaml", self._compose(model))
        project.add("compose.override.yaml", self._compose_override())
        project.add("Makefile", roles.MAKEFILE)
        project.add("modules.json", modules.document(self, model))
        project.add("README.md", self._readme(model))
        return project

    # -- write side: pure decide/evolve -------------------------------------------

    # module-level names are per-aggregate when a context has several aggregates
    # (their domain.py is shared), and stay plain for a single-aggregate context.
    # every aggregate is its own module (1001 M3), so these names are the same for each
    def _subject_root_const(self, agg: Aggregate, single: bool = True) -> str:
        return "SUBJECT_ROOT"

    def _apply_fn(self, agg: Aggregate, single: bool = True) -> str:
        return "evolve"

    def _admit_name(self, agg: Aggregate, single: bool = True) -> str:
        return "admit"

    def _fold_fn(self, agg: Aggregate, single: bool = True) -> str:
        return "fold"

    def _subject_fn(self, agg: Aggregate, single: bool = True) -> str:
        return "subject"

    def _admits_const(self, agg: Aggregate, single: bool = True) -> str:
        return "_ADMITS"

    def _aggregate_module(self, agg: Aggregate) -> str:
        return snake(agg.name)

    def _aggregate_module_of(self, event: Event) -> str:
        return snake(event.aggregate)

    def _single_aggregate(self, model: Model, agg: Aggregate) -> bool:
        return True

    def _domain_index(self, context: BoundedContext) -> str:
        """`<context>/domain.py`: the context's aggregates, their event types and states by name."""
        lines = [
            f'"""The aggregates of the `{context.name}` context (one module each, proposal 1001 M3), and',
            'their event types and states by name for the projections, policies and tests."""',
            "",
            "from __future__ import annotations",
            "",
            f"from {context.name}.aggregates import {', '.join(sorted(self._aggregate_module(a) for a in context.aggregates))}",
        ]
        for agg in context.aggregates:
            names = [self._event_const(e) for e in agg.events] + [self._state_class(agg)]
            lines.append(f"from {context.name}.aggregates.{self._aggregate_module(agg)} import {', '.join(names)}")
        exported = [self._aggregate_module(a) for a in context.aggregates]
        exported += [n for a in context.aggregates for n in [self._event_const(e) for e in a.events] + [self._state_class(a)]]
        lines += ["", "__all__ = ["] + [f'    "{name}",' for name in exported] + ["]"]
        return _file(lines)

    def _domain(self, aggregates: list[Aggregate]) -> str:
        # one aggregate: its event consts, subject root, state, evolve/fold and deciders
        single = True
        lines = [
            f'"""The `{aggregates[0].name}` aggregate (proposal 1001 M3): pure decide and evolve.',
            "",
            "Each `decide_<command>` admits against the 0001 state machine, then returns its new events;",
            "`evolve` folds one event into the immutable state and re-runs on every load, so it never",
            'admits. Framework-free, so the write side tests in memory."""',
            "",
            "from __future__ import annotations",
            "",
        ]

        body: list[str] = []
        for index, aggregate in enumerate(aggregates):
            body += [""] if index == 0 else ["", ""]
            body += self._domain_block(aggregate, single)
        replaces = any("return replace(" in line for line in body)
        lines += ["from dataclasses import dataclass, replace" if replaces else "from dataclasses import dataclass", ""]
        runtime = [name for name in ("feel", "inputs") if any(f"{name}." in line for line in body)]
        if runtime:
            lines.append(f"from shared import {', '.join(runtime)}")
        errors = [name for name in ("guard_violation", "illegal_transition", "invariant_violation")
                  if any(f"{name}(" in line for line in body)]
        if errors:
            lines.append(f"from shared.errors import {', '.join(errors)}")
        lines.append("from shared.events import DomainEvent")
        return _file(lines + body)

    def _domain_block(self, agg: Aggregate, single: bool) -> list[str]:
        cls = self._state_class(agg)
        sm = agg.state_machine
        lines = [f'{self._event_const(event)} = "{event.type}"' for event in agg.events]
        lines += ["", f'{self._subject_root_const(agg, single)} = "{self._subject_root(agg)}"']
        for cmd in agg.commands:
            schema = object_schema(agg.inputs(cmd), any_value=None if agg.free else agg.identity_field)
            lines.append(f"{self._input_const(cmd)} = {schema!r}")
            lines.append(f"{self._door_const(cmd)} = {self._door(agg, cmd)!r}")

        lines += ["", "", "@dataclass(frozen=True)", f"class {cls}:"]
        if sm is not None:
            for state in sm.states:
                lines.append(f'    {upper_const(state.name)} = "{state.name}"')
            lines.append("")
        lines.append(f"    {snake(agg.identity_field)}: str")
        for state_field in agg.non_identity_state():
            lines.append(f"    {snake(state_field.name)}: {py_type(state_field)} | None = None")
        if sm is not None:
            lines.append(f"    {self._status_attr(agg)}: str | None = None")

        apply_fn = self._apply_fn(agg, single)
        lines += ["", "", f"def {apply_fn}(state: {cls}, event: DomainEvent) -> {cls}:"]
        branches = [line for event in agg.events for line in self._fold_branch(agg, event)]
        lines += (["    data = event.data"] if any("data." in line for line in branches) else []) + branches
        lines.append("    return state")
        id_attr = snake(agg.identity_field)
        defaults = [f"{snake(f.name)}={default_literal(f)}" for f in agg.non_identity_state() if f.has_default]
        lines += [
            "", "",
            f"def initial({id_attr}: str) -> {cls}:",
            '    """Before the first event: the defaults of the schema; every other field is null until an event sets it."""',
            f"    return {cls}({', '.join([f'{id_attr}={id_attr}', *defaults])})",
            "", "",
            f"def {self._fold_fn(agg, single)}({id_attr}: str, events: list[DomainEvent]) -> {cls}:",
            '    """The state the events build (status undefined while there are none)."""',
            f"    state = initial({id_attr})",
            "    for event in events:",
            f"        state = {apply_fn}(state, event)",
            "    return state",
            "", "",
            f"def {self._subject_fn(agg, single)}({id_attr}: str) -> str:",
            f'    return f"{{{self._subject_root_const(agg, single)}}}/{{{id_attr}}}"',
        ]

        invariants = rules.invariants(agg).rules
        if invariants:
            lines += ["", "", "INVARIANTS = ["]
            lines += [f"    ({rule.name!r}, lambda state: {compile_predicate(rule.node, self._state_name(agg))})," for rule in invariants]
            lines += [
                "]",
                "", "",
                f"def keep_invariants(command: str, state: {cls}, events: list[DomainEvent], allowed: tuple = ()) -> list[DomainEvent]:",
                '    """0002: refuses the events when the state they lead to breaks an invariant; an allowed one does',
                '    not stop the command while it is broken already."""',
                "    after = state",
                "    for event in events:",
                f"        after = {apply_fn}(after, event)",
                "    for name, holds in INVARIANTS:",
                "        if not holds(after) and (name not in allowed or holds(state)):",
                "            raise invariant_violation(command, name)",
                "    return events",
            ]
        for cmd in agg.commands:
            lines += ["", ""] + self._decider(agg, cmd, single)
        if sm is not None:
            lines += ["", ""] + self._admit_fn(agg, single)
        else:
            lines += ["", "", f"def {self._admit_name(agg, single)}(command: str, state: {self._state_class(agg)}) -> None:",
                      '    """No state machine (0001): every command is admitted in every state."""']
        return lines

    @staticmethod
    def _status_attr(agg: Aggregate) -> str:
        """The state machine's state on the state class; a state field named `status` keeps its name."""
        fields = {snake(f.name) for f in agg.non_identity_state()} | {snake(agg.identity_field)}
        return "esdm_status" if "status" in fields else "status"

    def _fold_branch(self, agg: Aggregate, event: Event) -> list[str]:
        cls = self._state_class(agg)
        sm = agg.state_machine
        assigns: list[str] = []
        if event.lifecycle.value == "create":
            for field in agg.non_identity_state():
                stated = event.data.field(field.name)
                if stated is None:
                    continue
                key = self._payload_key(field.name)
                absent = default_literal(stated) if stated.has_default else f"state.{snake(field.name)}"
                assigns.append(f'{snake(field.name)}=data.get("{key}"{"" if stated.required else f", {absent}"}),')
        elif event.lifecycle.value != "delete":
            for field in event.data:
                if field.is_identity or not agg.state.has(field.name):
                    continue
                kept = "" if field.required else f", state.{snake(field.name)}"
                assigns.append(f'{snake(field.name)}=data.get("{self._payload_key(field.name)}"{kept}),')
        if sm is not None:
            target = sm.transition_target(event.name)
            if target is None and event.lifecycle.value == "create":
                target = sm.initial
            if target is not None:
                assigns.append(f"{self._status_attr(agg)}={cls}.{upper_const(target)},")

        lines = [f"    if event.type == {self._event_const(event)}:"]
        if event.lifecycle.value == "delete":
            lines.append("        # soft delete: the projection removes the row, the event stream stays intact")
        if not assigns:
            lines.append("        return state")
            return lines
        lines.append("        return replace(")
        lines.append("            state,")
        for assign in assigns:
            lines.append(f"            {assign}")
        lines.append("        )")
        return lines

    def _input_const(self, cmd: Command) -> str:
        return f"INPUT_{upper_const(cmd.name)}"

    def _door_const(self, cmd: Command) -> str:
        return f"DOOR_{upper_const(cmd.name)}"

    def _names_id(self, agg: Aggregate, cmd: Command) -> bool:
        """Whether the command may name the identity it creates."""
        return not agg.free and cmd.data.has(agg.identity_field)

    def _door(self, agg: Aggregate, cmd: Command) -> tuple[dict, tuple]:
        """What a command from outside must hold beyond its types: the value rules, and the fields of any content."""
        free = tuple(f.name for f in cmd.data if is_open(f) and not (self._names_id(agg, cmd) and f.name == agg.identity_field))
        return value_rules(agg, cmd), free

    def _key_values(self, cmd: Command, minted: str) -> dict[str, str]:
        """0007 section 8: what the keys of its boundary are for a bound command."""
        boundary = next((b for b in self._model.boundaries
                         if b.name == cmd.boundary and b.bounded_context == cmd.bounded_context), None)
        return {key.name: f"data[{key.field or key.name!r}]" if key.source == "command-payload"
                else repr(key.value) if key.source == "static" else minted
                for key in (boundary.keys if boundary is not None else ())}

    def _event_entry(self, agg: Aggregate, cmd: Command, field: Field) -> str | None:
        """A field of a new event: from the command, for a mutate from the state, else its default; None when nothing gives it."""
        key, sent = self._payload_key(field.name), cmd.data.field(field.name)
        if field.is_identity and not agg.free:
            return f'"{key}": state.{snake(agg.identity_field)},'
        if sent is not None:
            if sent.required or sent.has_default:
                return f'"{key}": data["{sent.name}"],'
            if field.has_default:
                return f'"{key}": data.get("{sent.name}", {default_literal(field)}),'
            return f'**inputs.stated("{key}", data, "{sent.name}"),'
        keys = self._key_values(cmd, f"state.{snake(agg.identity_field)}") if agg.free else {}
        if field.name in keys:
            return f'"{key}": {keys[field.name]},'
        if not cmd.is_create and agg.state.has(field.name):
            held = f"state.{snake(field.name)}"
            if field.required or field.has_default:
                # a stream of an older model may lack what the state needs today
                return f'"{key}": {held} if {held} is not None else {default_literal(field)},'
            return f'**inputs.given("{key}", {held}),'
        return f'"{key}": {default_literal(field)},' if field.has_default else None

    def _decider(self, agg: Aggregate, cmd: Command, single: bool) -> list[str]:
        cls = self._state_class(agg)
        lines = [f"def decide_{snake(cmd.name)}(state: {cls}, data: dict) -> list[DomainEvent]:"]
        if not cmd.is_create and agg.state_machine is not None:
            lines.append(f'    {self._admit_name(agg, single)}("{cmd.name}", state)')
        guard = self._guard(agg, cmd)
        if guard is not None:
            holds = compile_predicate(rules.guard(agg, guard), self._state_name(agg))
            lines.append(f"    if not {holds}:")
            lines.append(f'        raise guard_violation("{cmd.name}", {guard!r})')
        events = [event for event in map(agg.event, cmd.publishes) if event is not None]
        # with its last event the aggregate and its rules end
        guarded = bool(rules.invariants(agg).rules) and not rules.deletes(agg, cmd)
        lines.append(f'    return keep_invariants("{cmd.name}", state, [' if guarded else "    return [")
        for event in events:
            lines.append(f"        DomainEvent({self._event_const(event)}, {{")
            lines += [f"            {entry}" for field in event.data if (entry := self._event_entry(agg, cmd, field))]
            lines.append("        }),")
        allowed = tuple(rules.allowed_invariants(agg, cmd))
        lines.append("    ]" + (f", {allowed!r})" if guarded and allowed else ")" if guarded else ""))
        return lines

    def _state_name(self, agg: Aggregate):
        return lambda name: f"state.{self._state_attr(agg, name)}"

    def _state_attr(self, agg: Aggregate, name: str) -> str:
        """A name of a guard: a state field, else `status`, the state of the state machine."""
        return snake(name) if agg.state.has(name) or name != "status" else self._status_attr(agg)

    def _admit_fn(self, agg: Aggregate, single: bool) -> list[str]:
        # Per-command from-states: the union of all admitting states would wrongly
        # admit command A from a state only command B allows (C4: orders scenario).
        cls = self._state_class(agg)
        admits_const = self._admits_const(agg, single)
        admit_name = self._admit_name(agg, single)
        entries = []
        for cmd in agg.commands:
            if cmd.is_create:
                continue
            states = known(agg.state_machine).admitted_in(cmd.name)
            rendered = "".join(f"{cls}.{upper_const(s)}, " for s in states).strip()
            entries.append(f'    "{cmd.name}": ({rendered}),')
        return [
            f"{admits_const} = {{",
            *entries,
            "}",
            "",
            "",
            f"def {admit_name}(command: str, state: {cls}) -> None:",
            f"    if state.{self._status_attr(agg)} not in {admits_const}[command]:",
            f"        raise illegal_transition(command, state.{self._status_attr(agg)})",
        ]

    # -- write side: application service -------------------------------------------

    def _application(self, model: Model) -> str:
        app_class = self._app_class(model)
        aggregates = model.aggregates()
        refs = self._domain_refs(model)
        lines = [
            f'"""Application service for the `{model.domain}` domain (proposal 1001 M3 `run_<command>`).',
            "",
            "One method per command, the only caller of `shared.write`: HTTP views, policies and",
            "process managers all send commands through it. The read side is projected separately",
            '(see `projections.py` and the worker)."""',
            "",
            "from __future__ import annotations",
            "",
            "import functools",
            "",
            "from shared import inputs, otel, write",
        ]
        for context in model.bounded_contexts:
            if context.aggregates:
                lines.append(self._module_import(context.name, "domain", refs[context.name]))
        lines += ["", "", f"class {app_class}:"]
        blocks: list[list[str]] = []
        for aggregate in aggregates:
            ref = refs[aggregate.bounded_context]
            single = self._single_aggregate(model, aggregate)
            for cmd in aggregate.commands:
                blocks.append(self._service(aggregate, cmd, ref, single))
        body: list[str] = []
        for index, block in enumerate(blocks):
            if index > 0:
                body.append("")
            body += block
        if not any("functools." in line for line in body):
            lines = [line for line in lines if line != "import functools"]
        return _file(lines + (body or ["    pass"]))

    def _service(self, agg: Aggregate, cmd: Command, ref: str, single: bool) -> list[str]:
        ref = f"{ref}.{self._aggregate_module(agg)}"
        checked = self._judged(agg, cmd)
        subject = f"{ref}.{self._subject_fn(agg, single)}(identity)"
        fold = f"functools.partial({ref}.{self._fold_fn(agg, single)}, identity)"
        decide = f"{ref}.decide_{snake(cmd.name)}"
        lines = [
            f'    @otel.routed("commandRouter", "{cmd.domain}.{cmd.aggregate}.{cmd.name}")',
            f"    def {self._run_name(cmd)}(self, data: dict, door: bool = False) -> str:",
            f"        data = inputs.checked({ref}.{self._input_const(cmd)}, data)",
        ]
        if any(self._door(agg, cmd)):
            lines += ["        if door:", f"            data = write.at_door(*{ref}.{self._door_const(cmd)}, data)"]
        if not cmd.is_create:
            lines.append(f'        identity = write.subject_id("{cmd.name}", data["{agg.identity_field}"])')
        elif self._names_id(agg, cmd):
            lines.append(f'        identity = write.new_identity(data, "{agg.identity_field}", door)')
        else:
            lines.append("        identity = write.minted_id()")
        if cmd.is_create and not checked:
            return [*lines, f'        return write.create("{cmd.name}", {subject}, '
                            f"lambda: {decide}({ref}.initial(identity), data), identity)"]
        arguments = [f'"{cmd.name}"', subject, fold, f"lambda state: {decide}(state, data)", "identity"]
        if not checked:
            return [*lines, f"        return write.mutate({', '.join(arguments)})"]
        if cmd.is_create:
            arguments.append("creates=True")
        if any(found.boundary.name == cmd.boundary and found.boundary.bounded_context == cmd.bounded_context
               for found in self._boundaries):
            keys = ", ".join(f"{name!r}: {value}" for name, value in self._key_values(cmd, "identity").items())
            arguments.append(f"bound=({cmd.boundary!r}, {{{keys}}})")
        allowed = {name: tuple(names) for name, names in b0007.allowed(self._boundaries, agg, cmd).items()}
        if allowed:
            arguments.append(f"allowed={allowed!r}")
        return [*lines, f"        return write.mutate_checked({', '.join(arguments)})"]

    # -- read side: projections + finders -------------------------------------------

    def _projections(self, context: BoundedContext) -> str:
        folded = sorted({event.bounded_context for rm in context.read_models for _, event in self._projected(context, rm)})
        lines = [
            f'"""Read-side projections for the `{context.name}` context: fold events into MongoDB.',
            "",
            "One collection per read model (`rm_*`, proposal 1001 M12); each row's `_position` is the",
            "position of the last event folded into it, so an event handled again changes nothing.",
            "Each read model is a subscription of the worker with its own cursor (`subscriptions`).",
            'Rebuild one by dropping its collections and its cursor, then restarting the worker."""',
            "",
            "from __future__ import annotations",
            "",
            "from shared import inputs, keyed",
            "from shared.events import decoded",
            "from shared.rows import ReadModel",
            *(self._module_import(name, "domain", "domain" if name == context.name else f"{snake(name)}_domain") for name in folded),
            "",
        ]
        for rm in context.read_models:
            lines += self._read_model(context, rm)
        lines.append(f"READ_MODELS = [{', '.join(self._model_const(rm) for rm in context.read_models)}]")
        for rm in context.read_models:
            lines += ["", ""] + self._projection_fn(context, rm)
            lines += ["", ""] + self._key_fn(context, rm)
        if not any("inputs." in line for line in lines):
            lines = [line.replace(" inputs,", "") if line == "from shared import inputs, keyed" else line for line in lines]
        return _file(lines)

    @staticmethod
    def _model_const(rm: ReadModel) -> str:
        return upper_const(rm.name)

    def _read_model(self, context: BoundedContext, rm: ReadModel) -> list[str]:
        """The stored form of a read model: its collection, indexes, sort copies and search words."""
        key = rm.primary_key()
        sorts = q0008.store_sorts(context.queries, rm)
        copies = {name: f"_sort_{name}" for name, kind in sorts.items() if kind == "text"}
        search = self._searched(context, rm)
        indexes = [f'("{key}", {{"unique": True}})']
        indexes += [f'("{name}", {{}})' for name in q0008.index_fields(context.queries, rm)]
        for name in sorts:
            # the page's sort, then the key that breaks its ties: Mongo walks the index
            order = [*([copies[name]] if name in copies else []), name, *([key] if name != key else [])]
            if order != [key]:
                indexes.append("([" + ", ".join(f'("{attr}", 1)' for attr in order) + "], {})")
        if search is not None:
            indexes.append('("_words", {})')
            if search.get("branches"):
                indexes.append('("_branch", {})')
        lines = [f"{self._model_const(rm)} = ReadModel(", f'    "{self._rm_table(rm)}",', f'    "{key}",',
                 f"    indexes=({', '.join(indexes)},),"]
        if copies:
            lines.append(f"    copies={q0008._literal(copies)},")
        if sorts:
            lines.append(f"    sorts=({', '.join(repr(name).replace(chr(39), chr(34)) for name in sorts)},),")
        if search is not None:
            lines.append(f"    search={q0008._literal(search)},")
        anchor = self._anchor(context, rm)
        if any(event.lifecycle is Lifecycle.DELETE and event is not anchor for _, event in self._projected(context, rm)):
            lines.append("    removes=True,")
        return [*lines, ")"]

    def _key_fn(self, context: BoundedContext, rm: ReadModel) -> list[str]:
        """The row an event folds into, so the worker folds rows side by side and one row in order;
        an event the read model does not fold is skipped."""
        lines = [
            f"def key_{snake(rm.name)}(event):",
            '    """The row this event folds into, or keyed.SKIP for an event this read model ignores."""',
        ]
        by_key: dict[str, list[str]] = {}
        for aggregate, event in self._projected(context, rm):
            by_key.setdefault(self._row_key(rm, aggregate, event, "decoded(event)"), []).append(f"{self._domain_ref(context, event)}.{self._event_const(event)}")
        for expr, names in by_key.items():
            lines.append(f"    if event.type in ({''.join(f'{n}, ' for n in names).strip()}):")
            lines.append(f"        return {expr}")
        return lines + ["    return keyed.SKIP"]

    def _row_key(self, rm: ReadModel, agg: Aggregate, event: Event, data: str) -> str:
        """The row an event folds into: the read model's key when the event carries it (a row per
        entry of one subject), else the subject's identity."""
        pk = rm.primary_key()
        field = pk if event.data.has(pk) else agg.identity_field
        return f'{data}.get("{self._payload_key(field)}")'

    def _projection_fn(self, context: BoundedContext, rm: ReadModel) -> list[str]:
        lines = [
            f"def project_{snake(rm.name)}(event) -> None:",
            "    data = decoded(event)",
        ]
        events, anchor = self._projected(context, rm), self._anchor(context, rm)
        for index, (aggregate, event) in enumerate(events):
            lines.append(f"    {'elif' if index else 'if'} event.type == {self._domain_ref(context, event)}.{self._event_const(event)}:")
            lines += self._projection_op(rm, aggregate, event, self._inserts(aggregate, event, anchor))
        return lines

    def _anchor(self, context: BoundedContext, rm: ReadModel) -> Event | None:
        """The event that makes the row: the first create, whatever the prose of its rule says (0001)."""
        events = [event for _, event in self._projected(context, rm)]
        return next((event for event in events if event.lifecycle is Lifecycle.CREATE), events[0] if events else None)

    @staticmethod
    def _inserts(agg: Aggregate, event: Event, anchor: Event | None) -> bool:
        """The anchor writes a whole row, and so does every free-standing event that creates."""
        return event is anchor or (agg.free and event.lifecycle is Lifecycle.CREATE)

    def _domain_ref(self, context: BoundedContext, event: Event) -> str:
        module = "domain" if event.bounded_context == context.name else f"{snake(event.bounded_context)}_domain"
        return f"{module}.{self._aggregate_module_of(event)}"

    def _projected(self, context: BoundedContext, rm: ReadModel) -> list[tuple[Aggregate, Event]]:
        """The events a read model folds: those it names, else every event of its context."""
        if not rm.projections:
            return [(a, e) for a in context.aggregates for e in a.events]
        found = []
        for projection in rm.projections:
            aggregate = self._model.aggregate(projection.bounded_context, projection.aggregate)
            event = aggregate.event(projection.event) if aggregate is not None else None
            if aggregate is not None and event is not None:
                found.append((aggregate, event))
        return found

    def _projection_op(self, rm: ReadModel, agg: Aggregate, event: Event, inserts: bool) -> list[str]:
        pk = rm.primary_key()
        id_expr = self._row_key(rm, agg, event, "data")
        model = self._model_const(rm)
        if event.lifecycle is Lifecycle.DELETE and not inserts:
            return [f"        {model}.delete({id_expr}, event.position)"]
        sets: list[str] = []
        for column in rm.columns:
            payload_key = self._payload_key(column.name)
            if column.name == pk:
                continue
            if not event.data.has(column.name):
                if inserts:
                    absent = default_literal(column) if column.required or column.has_default else "None"
                    sets.append(f'"{column.name}": {absent},')
            elif inserts:
                sets.append(f'"{column.name}": {self._inserted(event, column, payload_key)},')
            elif column.name == agg.identity_field:
                continue
            elif known(event.data.field(column.name)).required:
                sets.append(f'"{column.name}": data.get("{payload_key}"),')
            else:
                sets.append(f'**inputs.stated("{column.name}", data, "{payload_key}"),')
        verb = "insert" if inserts else "update"
        return [f"        {model}.{verb}({id_expr}, {{", *(f"            {entry}" for entry in sets), "        }, event.position)"]

    def _finders(self, context: BoundedContext) -> str:
        used = sorted({
            self._model_const(rm)
            for q in context.queries
            if (rm := context.read_model(q.read_model))
        })
        lines = [
            '"""Query helpers over the read-model collections. Row keys are the app\'s own',
            'naming (what `/_dev/catalog` advertises as the read-model columns)."""',
            "",
            "from __future__ import annotations",
            "",
            *(["from shared import feel"] if any(q.constraints for q in context.queries) else []),
            *(["from shared.query import run_store"] if context.queries else []),
            *([f"from {context.name}.projections import {', '.join(used)}"] if used else []),
        ]
        for query in context.queries:
            rm = context.read_model(query.read_model)
            if rm is None:
                continue
            lines += ["", ""] + self._finder_fn(query, rm)
        return _file(lines)

    def _finder_fn(self, query, rm: ReadModel) -> list[str]:
        fn = snake(query.name)
        # 0008: the runtime filters, sorts and pages the rows the same way on every store
        const = self._spec_const(query)
        return q0008.spec_source(query, rm, const) + [
            "",
            "",
            f"def {fn}(query: dict[str, list[str]]) -> tuple[int, dict]:",
            f"    return run_store({const}, {self._model_const(rm)}.reader(), query)",
        ]

    # -- HTTP edge ---------------------------------------------------------------

    def _views(self, context: BoundedContext) -> str:
        lines = [
            '"""HTTP edge for the `' + context.name + "` context — the uniform domain surface (1003 §1).",
            "",
            "    POST /" + context.name + "/<command>   JSON body per the command's fields",
            "    GET  /" + context.name + "/<query>     {items, total}, params via query string (0008)",
            "",
            'A rejected domain rule (0001 transition / 0002 guard) is 409 with `{ "error": ... }`.',
            "Commands append to the event store; the worker projects them into the",
            'read models, so reads are eventually consistent with writes."""',
            "",
            "from __future__ import annotations",
            "",
            "from django.http import JsonResponse",
            "from django.views.decorators.csrf import csrf_exempt",
            "from django.views.decorators.http import require_http_methods",
            "",
            "from shared import inputs, otel" if context.queries else "from shared import inputs",
            *(["from shared.query import QueryRefusal, answered"] if context.queries else []),
            "from shared.runtime import get_app",
            *([f"from {context.name} import finders"] if context.read_models else []),
            "",
            "",
            "# --- commands -------------------------------------------------------------",
        ]
        for aggregate in context.aggregates:
            for cmd in aggregate.commands:
                lines += ["", ""] + self._command_view(aggregate, cmd)
        lines += ["", "", "# --- queries --------------------------------------------------------------"]
        for query in context.queries:
            lines += ["", ""] + self._query_view(query)
        return _file(lines)

    def _query_view(self, query) -> list[str]:
        fn = snake(query.name)
        lines = ['@require_http_methods(["GET"])', f"def {fn}(request):"]
        return lines + [
            "    try:",
            f'        body = otel.route("queryRouter", "{query.domain}.{query.bounded_context}.{query.name}", answered, '
            f"finders.{fn}, dict(request.GET.lists()))",
            "    except QueryRefusal as refusal:",
            "        return JsonResponse(refusal.body(), status=400)",
            "    return JsonResponse(body)",
        ]

    # -- policies -----------------------------------------------------------------
    # (_resolvable_policies is inherited from the base django adapter)

    def _policies_module(self, model: Model) -> str:
        refs = self._domain_refs(model)
        lines = [
            '"""Policies (proposal 1001 M10): stateless reactions. When one of their events occurs they send',
            "their commands, in order, through the application service. Each is a subscription of the",
            "worker with its own cursor. A domain refusal is final and logged; a lost race or any other",
            "failure raises, so the worker retries the event or halts on it. A command runs",
            "`caused_by` its event: handled again after a crash, a create finds the subject it minted",
            'taken by itself and a mutate finds its event on the subject, so neither repeats."""',
            "",
            "from __future__ import annotations",
            "",
            "import logging",
            "",
        ]
        body = [line for p in self._policies for line in ["", "", *self._policy_fn(p, refs)]]
        runtime = [name for name in ("feel", "inputs") if any(f"{name}." in line for line in body)]
        lines += [
            f"from shared import {', '.join([*runtime, 'keyed', 'reaction'])}",
            "from shared.errors import is_refusal",
            "from shared.events import decoded",
            "from shared.runtime import get_app",
        ]
        for context in sorted({event.bounded_context for p in self._policies for _, event in p.handles}):
            lines.append(self._module_import(context, "domain", refs[context]))
        lines += ["", 'log = logging.getLogger("policies")', *t.REACT.splitlines()]
        return _file(lines + body)

    def _policy_value(self, policy: r0005.PolicyPlan, source: Aggregate, event: Event, field: Field) -> tuple[str, bool] | None:
        """What an event gives a command field (a mapping first, 0005) and whether it always does; None when nothing does."""
        if field.name in policy.mapping:
            return compile_to_python(policy.mapping[field.name], self._event_name), True
        given = policy.by_name(source, event, field.name)
        return None if given is None else (self._event_name(given.name), given.required)

    def _event_name(self, name: str) -> str:
        return f'data.get("{self._payload_key(name)}")'

    def _policy_data(self, policy: r0005.PolicyPlan, source: Aggregate, event: Event, command: Command) -> str:
        entries = []
        for field in command.data:
            if field.name in policy.mapping:
                entries.append(compile_mapping([(field.name, policy.mapping[field.name])], {field.name: field}, self._event_name)[1:-1])
                continue
            given = policy.by_name(source, event, field.name)
            if given is None:
                # an absent field takes the default of the command, when it has one
                continue
            key = self._payload_key(given.name)
            entries.append(f'"{field.name}": data.get("{key}")' if given.required
                           else f'**inputs.stated("{field.name}", data, "{key}")')
        return "{" + ", ".join(entries) + "}"

    def _policy_fn(self, policy: r0005.PolicyPlan, refs: dict[str, str]) -> list[str]:
        def const(event: Event) -> str:
            return f"{refs[event.bounded_context]}.{self._aggregate_module_of(event)}.{self._event_const(event)}"

        name, sid = snake(policy.name), s0000.policy_id(policy.name)
        commands, targets = [], {}
        for source, event in policy.handles:
            sends, acts_on = [], []
            for aggregate, command in policy.emits:
                sends.append(f'            ("{command.name}", get_app().{self._run_name(command)}, '
                             f"{self._policy_data(policy, source, event, command)}),")
                identity = None if aggregate.free else command.data.field(aggregate.identity_field)
                value = None if identity is None else self._policy_value(policy, source, event, identity)
                if value is not None and value[0] not in acts_on:
                    acts_on.append(value[0])
            commands += [f"    if event.type == {const(event)}:", "        return [", *sends, "        ]"]
            targets[const(event)] = acts_on
        lines = [
            f"{upper_const(policy.name)}_CONSTRAINTS = [",
            *(f"    ({rule.name!r}, lambda data: {compile_predicate(rule.node, self._event_name)})," for rule in policy.constraints),
            "]",
            "", "",
        ] if policy.constraints else []
        return [
            *lines,
            f"def _commands_{name}(event, data: dict) -> list:",
            '    """What the policy sends for an event, in the order of the model."""',
            *commands,
            "    return []",
            "", "",
            f"def on_{name}(event) -> None:",
            f'    _react("{policy.name}", "{sid}", {f"{upper_const(policy.name)}_CONSTRAINTS" if policy.constraints else "[]"}, '
            f"_commands_{name}, event)",
            "", "",
            *self._policy_key_fn(policy, targets),
        ]

    def _policy_key_fn(self, policy: r0005.PolicyPlan, targets: dict[str, list[str]]) -> list[str]:
        """1002 section 9: a policy is ordered by the aggregate its command acts on, not by the subject of the event."""
        head = [f"def key_{snake(policy.name)}(event):"]
        ignored = [f"    if event.type not in ({''.join(f'{c}, ' for c in targets).strip()}):", "        return keyed.SKIP"]
        if any(len(acts_on) > 1 for acts_on in targets.values()):
            return [*head, '    """One event acts on several aggregates, so the events are handled one after the other."""',
                    *ignored, f'    return "{policy.name}"']
        if not any(targets.values()):
            return [*head, '    """The command mints its target, a subject no other event acts on: one lane per source, in feed order."""',
                    *ignored, "    return event.subject"]
        lines = [*head, '    """The aggregate the command acts on: one lane per target, in feed order."""', *ignored,
                 "    data = decoded(event)"]
        for const, acts_on in targets.items():
            if acts_on:
                lines += [f"    if event.type == {const}:", f"        return str({acts_on[0]})"]
        return [*lines, "    return event.subject"]

    # -- workers (0006, 0010) -----------------------------------------------------

    def _compose(self, model: Model) -> str:
        """eventstore (per target), readstore, and the api and worker roles of one image."""
        # one tag per compose project, so two stacks of one app never share an image
        image = "${COMPOSE_PROJECT_NAME:-" + snake(model.domain).replace("_", "-") + "}-app"
        env = dict(self.store["env"])
        env.update({"MONGO_URL": '"mongodb://readstore:27017"', "MONGO_DB": "app"})
        env_lines = "".join(f"      {k}: {v}\n" for k, v in env.items())
        env_lines += "".join(f"      {name}: ${{{name}:-}}\n" for name in self._env_names(model))
        services = [self.store["service"], roles.READSTORE]
        for role, extra in (("api", roles.API_EXTRA), ("worker", roles.WORKER_EXTRA)):
            # the api sizes its HTTP processes from its share, never from the host's cores
            share = '      APP_CPUS: "2"\n' if role == "api" else ""
            services.append(roles.fill(roles.ROLE, role=role, image=image, env=(share + env_lines).rstrip("\n"),
                                       extra=extra))
        secret = self.store["secret"][0]
        return (roles.fill(roles.COMPOSE_HEAD, kind=self.store["kind"], secret=secret) + "\n".join(services)
                + roles.fill(roles.COMPOSE_TAIL, secret=secret))

    def _compose_override(self) -> str:
        _, variable, local = self.store["secret"]
        return roles.fill(roles.COMPOSE_OVERRIDE, eventstore=self.store["local_service"], variable=variable, local=local)

    def _workers_module(self, model: Model) -> str:
        senders = [
            f'    "{cmd.domain}.{cmd.aggregate}.{cmd.name}": lambda app, data: app.{self._run_name(cmd)}(data),'
            for cmd in p0006.emitted_commands(model)
        ]
        imports = self._handler_imports(model)
        managers = "PROCESS_MANAGERS: list = []"
        if p0006.active(model):
            imports = ["from process_managers import DEFINITIONS", "from shared.process_engine import ProcessManager", *imports]
            managers = "PROCESS_MANAGERS = [ProcessManager(definition, send) for definition in DEFINITIONS]"
        imports.sort(key=lambda line: not line.startswith("from "))  # imports before stand-ins
        ids = {h: s0000.handler_id(h) for h in self._handler_names(model)}
        return roles.fill(t.WORKERS, imports="\n".join(imports), senders="\n".join(senders), managers=managers,
                          ids=json.dumps(ids, indent=4))

    def _shapes(self, model: Model) -> str:
        """Event type -> the schema of its payload (1002 section 15)."""
        shapes = {e.type: object_schema(e.data, self._payload_key) for a in model.aggregates() for e in a.events}
        return "{\n" + "".join(f"    {kind!r}: {shape!r},\n" for kind, shape in sorted(shapes.items())) + "}"

    def _readiness(self, model: Model) -> str:
        refs = self._projection_refs(model)
        imports, models = [], []
        for context in model.bounded_contexts:
            if context.read_models:
                imports.append(self._module_import(context.name, "projections", refs[context.name]))
            for rm in context.read_models:
                models.append(f'    ("{s0000.read_model_id(rm.name)}", {refs[context.name]}.{self._model_const(rm)}),')
        if p0006.active(model):
            imports.append("from shared import workers")
        return roles.fill(roles.READINESS, imports="\n".join(imports), models="\n".join(models),
                          managers="workers.PROCESS_MANAGERS" if p0006.active(model) else "[]")

    def _worker_command(self, model: Model) -> str:
        refs = self._projection_refs(model)
        policies = self._policies
        imports, subs = [], []
        for context in model.bounded_contexts:
            if not context.read_models:
                continue
            ref = refs[context.name]
            imports.append(self._module_import(context.name, "projections", ref))
            for rm in context.read_models:
                types = sorted({event.type for _, event in self._projected(context, rm)})
                subs.append(f'    feed.Subscription("{s0000.read_model_id(rm.name)}", frozenset({types!r}), '
                            f"{ref}.project_{snake(rm.name)}, {ref}.key_{snake(rm.name)}),")
        if policies:
            imports.append("import policies")
        for policy in policies:
            types = sorted({event.type for _, event in policy.handles})
            subs.append(f'    feed.Subscription("{s0000.policy_id(policy.name)}", frozenset({types!r}), '
                        f"policies.on_{snake(policy.name)}, policies.key_{snake(policy.name)}),")
        workers = bool(self._worker_names(model)) or bool(p0006.active(model))
        if workers:
            imports.append("from shared import workers")
            subs.append("    *workers.SUBSCRIPTIONS,")
        return roles.fill(roles.WORKER_COMMAND, imports="\n".join(imports), subscriptions="\n".join(subs),
                          managers="workers.PROCESS_MANAGERS" if p0006.active(model) else "[]")

    def _cursor_module(self, model: Model) -> str:
        policies = self._policies
        return roles.fill(roles.CURSOR, ids=json.dumps(s0000.ids(model, policies)),
                          at_end=json.dumps(s0000.at_end_ids(model, policies)),
                          renamed=json.dumps(s0000.renamed_ids(model, policies), indent=4))

    def _app_module(self, processes: bool) -> str:
        if processes:
            return roles.fill(roles.APP, process_import=roles.PROCESS_IMPORT, process_lookup=roles.PROCESS_LOOKUP,
                              halted_processes=roles.HALTED_PROCESSES)
        return roles.fill(roles.APP, process_import=roles.NO_PROCESS_IMPORT, process_lookup=roles.NO_PROCESS_LOOKUP,
                          halted_processes=roles.NO_HALTED_PROCESSES)

    def _env_example(self) -> str:
        return roles.fill(roles.ENV_EXAMPLE, host_ports=self.store["host_ports"]) + self.store["env_example"]

    # -- project-level files -----------------------------------------------------

    def _settings(self, model: Model) -> str:
        apps = ['"shared"'] + [f'"{c.name}"' for c in model.bounded_contexts]
        installed = "\n".join(f"    {a}," for a in apps)
        return _file([
            f'"""Django settings for the generated `{model.domain}` app.',
            "",
            f"Deliberately lean: no ORM. Events live in {self.store['kind']} (`shared/store.py`),",
            "read models, cursors and process instances in MongoDB. Django provides the HTTP edge,",
            'the management commands (`boot`, `worker`, `ops`) and the dev window (1003)."""',
            "",
            "from __future__ import annotations",
            "",
            "import os",
            "import secrets",
            "",
            "# the app signs nothing: no sessions, no cookies",
            'SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_urlsafe(50)',
            'DEBUG = os.environ.get("APP_DEBUG", "1") == "1"',
            "# /_dev/* and CORS for a domain console (1003); compose.override.yaml switches it on for local work",
            'DEV_CONSOLE = os.environ.get("DEV_CONSOLE") == "true"',
            'ALLOWED_HOSTS = ["*"]',
            "",
            "INSTALLED_APPS = [",
            installed,
            "]",
            "",
            "# every unanswered error is a JSON 500 (1001 M4)",
            "MIDDLEWARE = [",
            '    "shared.otel.Tracing",',
            '    "shared.cors.CorsMiddleware",',
            '    "shared.errors.JsonErrors",',
            '    "shared.readiness.Starting",',
            "]",
            "",
            'ROOT_URLCONF = "config.urls"',
            'WSGI_APPLICATION = "config.wsgi.application"',
            "",
            "DATABASES: dict = {}",
            "",
            "USE_TZ = True",
            'TIME_ZONE = "UTC"',
            "",
            "# everything goes to stderr: the stdout of `ops` is one JSON document",
            "LOGGING = {",
            '    "version": 1,',
            '    "disable_existing_loggers": False,',
            '    "formatters": {"line": {"format": "%(levelname)s %(name)s: %(message)s"}},',
            '    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "line"}},',
            '    "root": {"handlers": ["console"], "level": os.environ.get("LOG_LEVEL", "info").upper()},',
            '    "loggers": {"django": {"handlers": ["console"], "level": "ERROR", "propagate": False}},',
            "}",
        ])

    def _runtime(self, model: Model, primary: BoundedContext | None) -> str:
        app_class = self._app_class(model)
        ctx = primary.name if primary is not None else "app"
        return _file([
            '"""Process-wide application singleton. Stateless (every call goes to the event',
            "store), but kept behind get_app() so views, policies and process managers share",
            'one seam."""',
            "",
            "from __future__ import annotations",
            "",
            "_app = None",
            "",
            "",
            "def get_app():",
            "    global _app",
            "    if _app is None:",
            f"        from {ctx}.application import {app_class}",
            "",
            f"        _app = {app_class}()",
            "    return _app",
        ])

    def _dev_views(self, model: Model) -> str:
        lines = [
            '"""Dev-only window onto the app for an external domain console (1003): the model',
            "catalog, the authoring BPMN, and the newest events. Not part of the domain API: served",
            'only with DEV_CONSOLE=true."""',
            "",
            "from __future__ import annotations",
            "",
            "from pathlib import Path",
            "",
            "from django.http import HttpResponse, JsonResponse",
            "",
            "from shared import store",
            "",
            "_HERE = Path(__file__).resolve().parent",
            "",
            "# CloudEvents event type -> (aggregate name, ESDM event name) for the 1003 rows",
            "_EVENTS = {",
        ]
        for aggregate in model.aggregates():
            for event in aggregate.events:
                lines.append(f'    "{event.type}": ("{aggregate.name}", "{event.name}"),')
        lines.append("}")
        lines.append(t.DEV_VIEWS_TAIL)
        return _file(lines)

    # -- GWT tests over the pure deciders -----------------------------------------

    def _test(self, model: Model, feature: Feature) -> str:
        aggregate = known(model.aggregate(feature.bounded_context, feature.aggregate))
        single = self._single_aggregate(model, aggregate)
        has_rejection = any(s.is_rejection() for s in feature.scenarios)
        lines = [
            '"""Write-side lifecycle tests — the GWT scenarios of the `' + feature.name + "` feature",
            "run against the pure deciders (fold the given events, decide, compare events),",
            'so neither a database nor the event store is needed."""',
            "",
            "from __future__ import annotations",
            "",
        ]
        if has_rejection:
            lines += ["import pytest", "", "from shared.errors import DomainViolation"]
        body: list[str] = []
        for scenario in feature.scenarios:
            body += ["", ""] + self._scenario(aggregate, scenario, single)
        if any("DomainEvent(" in line for line in body):
            lines.append("from shared.events import DomainEvent")
        lines.append(f"from {feature.bounded_context} import domain")
        return _file(lines + body)

    def _scenario(self, aggregate: Aggregate, scenario, single: bool = True) -> list[str]:
        cls = self._state_class(aggregate)
        id_attr = snake(aggregate.identity_field)
        scenario_id = self._scenario_identity(aggregate, scenario)
        apply_fn = self._apply_fn(aggregate, single)
        module = f"domain.{self._aggregate_module(aggregate)}"
        lines = [
            f"def test_{snake(scenario.name)}():",
            f"    state = {module}.{cls}({id_attr}={_py_literal(scenario_id)})",
        ]
        for example in scenario.given:
            event = aggregate.event(example.event)
            if event is None:
                continue
            lines += [
                f"    state = {module}.{apply_fn}(",
                "        state,",
                f"        DomainEvent(domain.{self._event_const(event)}, "
                f"{self._data_literal(event.data, example.data, self._payload_key)}),",
                "    )",
            ]
        cmd = next((c for c in aggregate.commands if c.name == scenario.command_name), None)
        call = self._decider_call(aggregate, cmd, scenario.command_data)
        if scenario.is_rejection():
            lines.append("    with pytest.raises(DomainViolation):")
            lines.append(f"        {call}")
            return lines
        lines.append(f"    events = {call}")
        type_consts = []
        for example in scenario.then_events:
            event = aggregate.event(example.event)
            if event is not None:
                type_consts.append(f"domain.{self._event_const(event)}")
        lines.append(f"    assert [e.type for e in events] == [{', '.join(type_consts)}]")
        index = 0
        for example in scenario.then_events:
            event = aggregate.event(example.event)
            if event is None:
                continue
            declared = self._declared_literal(event.data, example.data)
            if declared != "{}":
                lines.append(f"    expected_{index} = {declared}")
                lines.append(
                    f"    assert {{k: events[{index}].data[k] for k in expected_{index}}} == expected_{index}"
                )
            index += 1
        return lines

    def _scenario_identity(self, aggregate: Aggregate, scenario) -> str:
        id_field = aggregate.identity_field
        if scenario.command_data.get(id_field) is not None:
            return str(scenario.command_data[id_field])
        for example in [*scenario.then_events, *scenario.given]:
            if example.data.get(id_field) is not None:
                return str(example.data[id_field])
        return ""

    def _decider_call(self, aggregate: Aggregate, cmd: Command | None, data: dict) -> str:
        if cmd is None:
            return "[]"
        return f"domain.{self._aggregate_module(aggregate)}.decide_{snake(cmd.name)}(state, {self._data_literal(cmd.data, data, str)})"

    def _data_literal(self, fields, data: dict, key) -> str:
        """The declared fields a scenario gives, and the empty value of a required one it leaves out."""
        parts = []
        for field in fields:
            if field.name in data:
                parts.append(f'"{key(field.name)}": {_py_literal(data[field.name])}')
            elif field.required and not field.is_identity:
                parts.append(f'"{key(field.name)}": {default_literal(field)}')
        return "{" + ", ".join(parts) + "}"

    def _declared_literal(self, fields, data: dict) -> str:
        # only the scenario-declared fields: subset-match the emitted event so an
        # undeclared command-set field (e.g. state-machine status) is not forced to a zero.
        parts = [
            f'"{self._payload_key(field.name)}": {_py_literal(data[field.name])}'
            for field in fields
            if field.name in data
        ]
        return "{" + ", ".join(parts) + "}"

    # -- README --------------------------------------------------------------------

    def _readme(self, model: Model) -> str:
        primary = next((c for c in model.bounded_contexts if c.aggregates), None)
        ctx = primary.name if primary is not None else "app"
        return _file([
            f"# {model.domain} (generated)",
            "",
            f"Generated by **esdm-2-python** (`{self.store['name']}` target) from the `{model.domain}`",
            "ESDM model. Do not edit by hand: change the model and regenerate. The layout follows the",
            "runtime module map of proposal 1001 (`modules.json` lists every module and function).",
            "",
            "## Architecture",
            "",
            f"- **Write side** (`{ctx}/aggregates/*.py`, `application.py`, `shared/write.py`): HTTP",
            "  `POST /<context>/<command>` calls `run_<command>`, which loads the subject's events",
            "  (`/<aggregate>/<id>`), folds the pure state, runs the pure decider (0001 admit, 0002",
            "  guards) and appends under a precondition: the subject pristine on a create, on the",
            "  version it read on a mutate (a lost race decides again).",
            *self.store["readme"],
            "- **Read side** (`<context>/projections.py`, the worker): every read model, policy,",
            "  process manager and outbound handler is a subscription with its own cursor in",
            "  **MongoDB** (`subscriptions`); rows (`rm_*`) carry the position of their last event,",
            "  so an event handled again changes nothing. Reads are eventually consistent.",
            "- **Failures** (proposal 1002): a transient failure retries with backoff and counts",
            "  nothing; any other counts, and the third halts that subscription (or process instance)",
            "  on the event. Counts and halts are stored, a restart keeps them; `ops` repairs them.",
            "",
            "## Roles",
            "",
            "One image, `APP_ROLE` picks the role: `api` (HTTP: commands, queries, `/health`),",
            "`worker` (subscriptions and the process engine, no HTTP) or `all` (both, for",
            "local debugging). Each role probes its stores at boot and exits 78 on a configuration",
            "error (a wrong credential, a missing database, an unknown host).",
            "",
            "```sh",
            "docker compose exec worker ops status                 # exit 0: nothing halted or degraded",
            "docker compose exec worker ops retry <subscription>   # try the halted event again",
            "docker compose exec worker ops skip <subscription> <eventId>",
            "docker compose exec worker ops retry-instance <pm> <instance>",
            "docker compose exec worker ops skip-instance <pm> <instance> <commandId>",
            "```",
            "",
            *SERVER_README,
            "## Run",
            "",
            "```sh",
            "docker compose up -d --build      # eventstore + readstore + api (:8080) + worker",
            "curl -s localhost:8080/health/ready",
            "```",
            "",
            "`docker compose up` also reads `compose.override.yaml`: a known secret for the event store, both",
            "stores and the api on 127.0.0.1, and the domain console.",
            "",
            "## Deploy and operate",
            "",
            f"- `{self.store['secret'][0]}=... docker compose -f compose.yaml up -d` starts the stack without the",
            "  local settings. It publishes the port of the api only, and refuses to start without the variable.",
            "  A plain `docker compose up` is for local work: it opens the stores and the console.",
            "- The read store (MongoDB) has no login. It can be reached inside the compose network only: keep",
            "  other services out of it.",
            "- On `docker compose stop` the api answers the requests it has, for up to 8 s, and the worker",
            "  finishes the events it has started and saves its cursors.",
            "- Run one worker. With several every event still has its effect once, but an outbound call may go",
            "  out once per worker, with the same `Idempotency-Key`.",
            "- Restore both stores from the same moment, or a read store that is older than the event store, never",
            "  a newer one: the worker refuses to start (exit 78) when the event store is not the one its read",
            "  store has read. When only the newer read store is left, stop the app and empty it: the read models",
            "  are built again from the first event. Policies, process managers and outbound handlers begin at the",
            "  newest event. They send nothing twice, but what they had not handled is passed over, and running",
            "  process instances are gone with their timers.",
            "- A command that answers 503 may be stored or not. Repeat a create with an id of your own, and read",
            "  before you repeat a change.",
            "- `GET /health` answers 200 also when something is wrong: read `status`. `worker` is `DEGRADED` when no",
            "  worker was heard of for 60 s.",
            "",
            "Run the write-side lifecycle tests (in memory, no services):",
            "",
            "```sh",
            "pip install -r requirements.txt",
            "python -m pytest -q",
            "```",
            "",
            "## Domain console",
            "",
            "With `DEV_CONSOLE=true` (set by `compose.override.yaml`) the app serves the **domain-console",
            "contract** (esdm-extensions 1003): `GET /_dev/catalog`, `GET /_dev/bpmn` and `GET /_dev/events`,",
            "plus permissive CORS. Without it these paths answer 404.",
            "Point the stack-agnostic **esdm-vue-reader** viewer at `http://localhost:8080`.",
        ])


class DjangoEventSourcingAdapter(DjangoAppAdapter):
    """Events in PostgreSQL (`eventstore` table), everything else in MongoDB."""

    store = stores.POSTGRES


class DjangoEventSourcingDbAdapter(DjangoAppAdapter):
    """Events in EventSourcingDB, everything else in MongoDB."""

    store = stores.ESDB
