"""The Django adapter: one app, two event stores.

Turns a `Model` into a runnable Django app (CQRS, event sourcing, an api and a worker
role of one image). The write side folds pure aggregate state and runs pure deciders
over the event store port `shared/store.py` (M1 of proposal 1001); the read side,
cursors, statuses and process-manager instances live in MongoDB on both targets. Only
the store port, its compose service and its settings differ per target (`stores.py`).
"""

from __future__ import annotations

import json

from ...feel import compile_to_python
from ...inputs import INPUTS, read_expr
from ...mapping import parse as parse_mapping
from ...model import Aggregate, BoundedContext, Command, Event, Feature, Model, Policy, ReadModel
from ...names import camel, singular, snake, studly, upper_const
from ...project import GeneratedProject
from ... import boundaries as b0007
from ... import external as x0010
from ... import process_managers as p0006
from ... import queries as q0008
from ... import servers
from ... import subscriptions as s0000
from ... import wave_tests
from . import modules, roles, stores
from . import templates as t
from .types import coerce_payload, dataclass_default, default_literal, is_mutable_default, py_type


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

    guard_receiver = "state"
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

    def _carries_identity(self, agg: Aggregate) -> bool:
        # A create whose command declares the identity field is caller-supplied (a
        # policy passes through its source aggregate's id, or app code composes one).
        create = agg.create_command()
        return create is not None and create.data.has(agg.identity_field)

    def _catalog(self, model: Model) -> str:
        contexts = []
        for context in model.bounded_contexts:
            commands = []
            for aggregate in context.aggregates:
                sm = aggregate.state_machine
                for cmd in aggregate.commands:
                    guard = None
                    if cmd.lifecycle.value != "create" and sm is not None:
                        admit = sm.admit_for(cmd.name)
                        if admit is not None:
                            guard = {"from": list(admit.from_states), "when": admit.when}
                    commands.append({
                        "name": cmd.name,
                        "lifecycle": cmd.lifecycle.value,
                        "path": self._path(context.name, cmd.name),
                        "fields": [{"name": f.name, "type": f.json_type, "feel": None} for f in cmd.data],
                        "guard": guard,
                    })
            queries = []
            for query in context.queries:
                rm = context.read_model(query.read_model)
                entry = {
                    "name": query.name,
                    "path": self._path(context.name, query.name),
                    "kind": "get" if query.is_get() else "list",
                    "params": q0008.catalog_params(query, rm),
                    "readModel": query.read_model,
                    "envelope": True,
                }
                search = q0008.catalog_search(query, rm)
                if search is not None:
                    entry["search"] = search
                queries.append(entry)
            read_models = []
            for rm in context.read_models:
                list_query = next(
                    (q for q in context.queries if q.read_model == rm.name and not q.is_get()), None
                )
                read_models.append({
                    "name": rm.name,
                    "columns": [{"name": c.name, "type": c.json_type, "identity": c.is_identity} for c in rm.columns],
                    "listPath": self._path(context.name, list_query.name) if list_query else None,
                    "stateMachine": None,
                })
            contexts.append({
                "name": context.name,
                "commands": commands,
                "queries": queries,
                "readModels": read_models,
            })
        # Keep the console's model inventory complete.  Policies are not owned by a
        # bounded context, so advertise them beside contexts, like the module map does.
        catalog = {
            "domain": model.domain,
            "contexts": contexts,
            "policies": [policy.name for policy in model.policies],
        }
        if model.external_systems:
            catalog["externalSystems"] = x0010.catalog(model)
        return json.dumps(catalog, indent=4) + "\n"

    def _checks_boundary(self, model: Model | None, agg: Aggregate, cmd: Command) -> bool:
        if model is None:
            return False
        consulted = b0007.consulted_events(model)
        return any((agg.bounded_context, agg.name, e) in consulted for e in cmd.publishes)

    def _command_view(self, cmd: Command, is_create: bool) -> list[str]:
        fn = snake(cmd.name)
        call_args = ", ".join(read_expr(f, default_literal(f)) for f in cmd.data)
        lines = [
            "@csrf_exempt",
            '@require_http_methods(["POST"])',
            f"def {fn}(request):",
            "    app = get_app()",
            f'    result = _run(app, lambda: _command(request, "{cmd.domain}.{cmd.aggregate}.{cmd.name}", '
            f'lambda data: app.run_{fn}({call_args})), "{cmd.name}")',
        ]
        if is_create:
            lines += [
                "    if isinstance(result, HttpResponse):",
                "        return result",
                '    return JsonResponse({"id": result})',
            ]
        else:
            lines.append('    return result if isinstance(result, HttpResponse) else '
                         'JsonResponse({"id": str(_payload(request).get("id", ""))})')
        return lines

    def _config_urls(self, model: Model) -> str:
        shared = "from shared import health, hooks" if model.inbound else "from shared import health"
        lines = ["from django.urls import include, path", "", shared, "", "urlpatterns = ["]
        for context in model.bounded_contexts:
            if context.aggregates or context.queries:
                lines.append(f'    path("{context.name}/", include("{context.name}.urls")),')
        lines += [
            '    path("_dev/", include("dev.urls")),',
            '    path("health", health.health),',
            '    path("health/subscriptions", health.health_subscriptions),',
        ]
        if model.inbound:
            lines.append("    *[path(route, view) for route, view in hooks.VIEWS.items()],")
        lines.append("]")
        return _file(lines)

    def _env_names(self, model: Model) -> list[str]:
        return x0010.env_names(model)

    def _external_files(self, model: Model, project) -> None:
        if not x0010.active(model):
            return
        project.add("shared/external.py", x0010.module_source(model))
        if model.inbound:
            project.add("shared/hooks.py", self._hooks_module(model))

    def _guard_expr(self, agg: Aggregate, cmd: Command) -> tuple[str, str] | None:
        sm = agg.state_machine
        if sm is None:
            return None
        admit = sm.admit_for(cmd.name)
        if admit is None or not admit.when:
            return None
        return feel_guard(admit.when, self.guard_receiver)

    def _handler_imports(self, model: Model) -> list[str]:
        if x0010.active(model):
            return ["from shared.external import HANDLERS"]
        return ["HANDLERS: list = []"]

    def _handler_names(self, model: Model) -> list[str]:
        return x0010.handler_names(model)

    def _has_inbound(self, model: Model) -> bool:
        return bool(model.inbound)

    def _hooks_module(self, model: Model) -> str:
        dispatch = [
            f'    "{cmd.name}": lambda app, data: app.run_{snake(cmd.name)}({self._command_args(model, cmd)}),'
            for cmd in x0010.route_commands(model)
        ]
        return x0010.HOOKS % {"dispatch": "\n".join(dispatch)}

    def _id_param(self, entity: str) -> str:
        return f"{snake(singular(entity))}_id"

    def _load_id_param(self, agg: Aggregate, cmd: Command) -> str:
        # The aggregate-id param can collide with a same-named command data field
        # (e.g. `accountId` on the `account` aggregate -> both snake to `account_id`);
        # rename the id param so the field keeps its own value and the signature stays valid.
        id_param = self._id_param(agg.name)
        taken = {snake(f.name) for f in cmd.data if not f.is_identity}
        while id_param in taken:
            id_param = "aggregate_id" if id_param != "aggregate_id" else id_param + "_"
        return id_param

    def _path(self, context: str, name: str) -> str:
        return f"/{context}/{name}"

    def _policy_lane(self, command: Command, target: str | None, source: str) -> list[str]:
        """The body of a policy's key function: one lane per target subject, and per source
        when the create mints a subject no other event can act on."""
        if target is None:
            return [
                f'    """{command.name} mints a new subject per event: one lane per source, in feed order."""',
                f"    return {source}",
            ]
        return [
            f'    """The subject {command.name} acts on: one lane per target, in feed order."""',
            f"    return {target}",
        ]

    def _resolvable_policies(self, model: Model) -> list[Policy]:
        resolved = []
        for policy in model.policies:
            handle = model.aggregate(policy.handle_context, policy.handle_aggregate)
            emit = model.aggregate(policy.emit_context, policy.emit_aggregate)
            if handle is None or emit is None or handle.event(policy.handle_event) is None:
                continue
            if not any(c.name == policy.emit_command for c in emit.commands):
                continue
            resolved.append(policy)
        return resolved

    def _rm_table(self, rm: ReadModel) -> str:
        return "rm_" + snake(rm.name)

    def _search_const(self, rm: ReadModel) -> str:
        return f"{upper_const(rm.name)}_SEARCH"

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

    def _worker_ids(self, model: Model) -> str:
        """The family subscription id of each process-manager and handler feed."""
        pairs = self._worker_pairs(model)
        if not pairs:
            return "{}"
        return "{\n" + "".join(f'    "{k}": "{v}",\n' for k, v in pairs) + "}"

    def _worker_names(self, model: Model) -> list[str]:
        return [f"pm:{pm.name}" for pm in p0006.active(model)] + [f"handler:{h}" for h in self._handler_names(model)]

    def _worker_pairs(self, model: Model) -> list[tuple[str, str]]:
        pairs = [(f"pm:{pm.name}", s0000.process_manager_id(pm.name)) for pm in p0006.active(model)]
        return pairs + [(f"handler:{h}", s0000.handler_id(h)) for h in self._handler_names(model)]

    def _zero_value(self, field):
        return {"string": "", "boolean": False, "integer": 0, "number": 0.0}.get(field.json_type)

    # -- name derivations ------------------------------------------------------

    def _event_const(self, event: Event) -> str:
        return upper_const(event.name)

    def _state_class(self, agg: Aggregate) -> str:
        return studly(agg.name) + "State"

    def _collection_const(self, rm: ReadModel) -> str:
        return upper_const(rm.name) + "_COLLECTION"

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
        if self._resolvable_policies(model):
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
        project.add("shared/inputs.py", INPUTS)
        project.add("shared/events.py", stores.EVENTS.replace("%(source)s", self._source(model, options))
                    .replace("%(shapes)s", self._shapes(model)))
        project.add("shared/store.py", self.store["store_source"])
        project.add("shared/write.py", t.WRITE + (t.WRITE_CHECKED if has_boundaries else ""))
        # the read API (1001 M13, M14) is in every app, also one whose model declares no query
        project.add("shared/mongo.py", t.MONGO + t.MONGO_ROWS)
        project.add("shared/runtime.py", self._runtime(model, primary))
        project.add("shared/subscriptions.py", s0000.RUNTIME_SOURCE)
        project.add("shared/keyed.py", s0000.KEYED_SOURCE)
        project.add("shared/reaction.py", s0000.REACTION_SOURCE)
        project.add("shared/cursor.py", self._cursor_module(model))
        project.add("shared/feed.py", roles.FEED)
        project.add("shared/app.py", self._app_module(processes))
        project.add("shared/health.py", roles.HEALTH)
        project.add("shared/query.py", q0008.RUNTIME_SOURCE)
        project.add("shared/management/__init__.py", "")
        project.add("shared/management/commands/__init__.py", "")
        project.add("shared/management/commands/worker.py", self._worker_command(model))
        project.add("shared/management/commands/boot.py", self._boot_command(model))
        project.add("shared/management/commands/ops.py", roles.OPS_COMMAND)
        if self.store.get("verify_command"):
            project.add("shared/management/commands/eventstore_verify.py", self.store["verify_command"])
        if processes:
            project.add("process_managers.py", p0006.definitions_source(model))
        if has_workers or processes:
            project.add("shared/pm_engine.py", p0006.ENGINE_SOURCE)
        self._external_files(model, project)
        if has_workers or processes:
            project.add("shared/workers.py", self._workers_module(model))

        project.add("dev/__init__.py", "")
        project.add("dev/views.py", self._dev_views(model))
        project.add("dev/urls.py", t.DEV_URLS)
        project.add("dev/catalog.json", self._catalog(model))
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
            "Each `decide_<command>` admits against the 0001 state machine, then returns new events;",
            "`evolve` folds one event into the immutable state and re-runs on every load, so it never",
            'admits. Framework-free, so the write side tests in memory."""',
            "",
            "from __future__ import annotations",
            "",
        ]
        needs_field = any(
            is_mutable_default(state_field)
            for aggregate in aggregates
            for state_field in aggregate.non_identity_state()
        )
        imports = "dataclass, field, replace" if needs_field else "dataclass, replace"
        lines += [f"from dataclasses import {imports}", ""]
        err = []
        if any(a.state_machine is not None for a in aggregates):
            err.append("IllegalTransition")
        if any(self._guard_expr(a, c) for a in aggregates for c in a.commands):
            err.append("GuardViolation")
        if err:
            lines.append(f"from shared.errors import {', '.join(err)}")
        lines.append("from shared.events import DomainEvent")

        for index, aggregate in enumerate(aggregates):
            lines += [""] if index == 0 else ["", ""]
            lines += self._domain_block(aggregate, single)
        return _file(lines)

    def _domain_block(self, agg: Aggregate, single: bool) -> list[str]:
        cls = self._state_class(agg)
        sm = agg.state_machine
        lines = [f'{self._event_const(event)} = "{event.type}"' for event in agg.events]
        lines += ["", f'{self._subject_root_const(agg, single)} = "{self._subject_root(agg)}"']

        lines += ["", "", "@dataclass(frozen=True)", f"class {cls}:"]
        if sm is not None:
            for state in sm.states:
                lines.append(f'    {upper_const(state.name)} = "{state.name}"')
            lines.append("")
        lines.append(f"    {snake(agg.identity_field)}: str")
        for state_field in agg.non_identity_state():
            lines.append(f"    {snake(state_field.name)}: {py_type(state_field)} = {dataclass_default(state_field)}")
        if sm is not None:
            lines.append(f"    {self._status_attr(agg)}: str | None = None")

        apply_fn = self._apply_fn(agg, single)
        lines += ["", "", f"def {apply_fn}(state: {cls}, event: DomainEvent) -> {cls}:"]
        lines.append("    data = event.data")
        for event in agg.events:
            lines += self._fold_branch(agg, event)
        lines.append("    return state")
        id_attr = snake(agg.identity_field)
        lines += [
            "", "",
            f"def {self._fold_fn(agg, single)}({id_attr}: str, events: list[DomainEvent]) -> {cls}:",
            '    """The state the events build (status undefined while there are none)."""',
            f"    state = {cls}({id_attr}={id_attr})",
            "    for event in events:",
            f"        state = {apply_fn}(state, event)",
            "    return state",
            "", "",
            f"def {self._subject_fn(agg, single)}({id_attr}: str) -> str:",
            f'    return f"{{{self._subject_root_const(agg, single)}}}/{{{id_attr}}}"',
        ]

        create = agg.create_command()
        for cmd in agg.commands:
            event = agg.event(cmd.primary_event() or "")
            if event is None:
                continue
            lines += ["", ""] + self._decider(agg, cmd, event, cmd is create, single)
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
                if event.data.has(field.name):
                    key = self._payload_key(field.name)
                    assigns.append(f'{snake(field.name)}=data.get("{key}", {default_literal(field)}),')
                else:
                    assigns.append(f"{snake(field.name)}={default_literal(field)},")
        elif event.lifecycle.value != "delete":
            for field in event.data:
                if field.is_identity or not agg.state.has(field.name):
                    continue
                key = self._payload_key(field.name)
                assigns.append(f'{snake(field.name)}=data.get("{key}", {default_literal(field)}),')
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

    def _decider(self, agg: Aggregate, cmd: Command, event: Event, is_create: bool, single: bool) -> list[str]:
        cls = self._state_class(agg)
        params = "".join(f", {snake(f.name)}: {py_type(f)}" for f in cmd.data if not f.is_identity)
        lines = [f"def decide_{snake(cmd.name)}(state: {cls}{params}) -> list[DomainEvent]:"]
        sm = agg.state_machine
        if not is_create and sm is not None and sm.admit_for(cmd.name) is not None:
            lines.append(f'    {self._admit_name(agg, single)}("{cmd.name}", state)')
        guard = self._guard_expr(agg, cmd)
        if not is_create and guard is not None:
            expr, requirement, prelude = guard
            lines += [f"    {line}" for line in prelude]
            lines.append(f"    if {expr}:")
            lines.append(f'        raise GuardViolation("{cmd.name}", {json.dumps(requirement)})')

        carried = {f.name for f in cmd.data if not f.is_identity}
        entries, from_state = [], []
        for field in event.data:
            key = self._payload_key(field.name)
            if field.is_identity:
                entries.append(f'"{key}": state.{snake(agg.identity_field)},')
            elif field.name in carried:
                entries.append(f'"{key}": {snake(field.name)},')
            elif not is_create and agg.state.has(field.name):
                entries.append(f'"{key}": state.{snake(field.name)},')
                from_state.append(field.name)
            else:
                entries.append(f'"{key}": {default_literal(field)},')
        if from_state:
            lines.append(f"    # carry current {', '.join(from_state)} into the event")
        lines.append("    return [")
        lines.append(f"        DomainEvent({self._event_const(event)}, {{")
        for entry in entries:
            lines.append(f"            {entry}")
        lines.append("        }),")
        lines.append("    ]")
        return lines

    def _admit_fn(self, agg: Aggregate, single: bool) -> list[str]:
        # Per-command from-states: the union of all admitting states would wrongly
        # admit command A from a state only command B allows (C4: orders scenario).
        cls = self._state_class(agg)
        admits_const = self._admits_const(agg, single)
        admit_name = self._admit_name(agg, single)
        entries = []
        for admit in agg.state_machine.admits:
            rendered = ", ".join(f"{cls}.{upper_const(s)}" for s in admit.from_states)
            trailing = "," if len(admit.from_states) == 1 else ""
            entries.append(f'    "{admit.command}": ({rendered}{trailing}),')
        return [
            f"{admits_const} = {{",
            *entries,
            "}",
            "",
            "",
            f"def {admit_name}(command: str, state: {cls}) -> None:",
            f"    if state.{self._status_attr(agg)} not in {admits_const}[command]:",
            f"        raise IllegalTransition(command, state.{self._status_attr(agg)})",
        ]

    # -- write side: application service -------------------------------------------

    def _application(self, model: Model) -> str:
        app_class = self._app_class(model)
        aggregates = model.aggregates()
        refs = self._domain_refs(model)
        checked = bool(b0007.consulted_events(model))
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
            "from shared import otel, write",
        ]
        for context in model.bounded_contexts:
            if context.aggregates:
                lines.append(self._module_import(context.name, "domain", refs[context.name]))
        lines += ["", "", f"class {app_class}:"]
        blocks: list[list[str]] = []
        for aggregate in aggregates:
            ref = refs[aggregate.bounded_context]
            single = self._single_aggregate(model, aggregate)
            create = aggregate.create_command()
            for cmd in aggregate.commands:
                if aggregate.event(cmd.primary_event() or "") is None:
                    continue
                blocks.append(self._service(aggregate, cmd, ref, single, cmd is create, checked))
        body: list[str] = []
        for index, block in enumerate(blocks):
            if index > 0:
                body.append("")
            body += block
        if not any("functools." in line for line in body):
            lines = [line for line in lines if line != "import functools"]
        return _file(lines + (body or ["    pass"]))

    def _service(self, agg: Aggregate, cmd: Command, ref: str, single: bool, is_create: bool, checked: bool) -> list[str]:
        cls = self._state_class(agg)
        ref = f"{ref}.{self._aggregate_module(agg)}"
        id_attr = snake(agg.identity_field)
        fold = f"functools.partial({ref}.{self._fold_fn(agg, single)}, {{id}})"
        subject = f"{ref}.{self._subject_fn(agg, single)}({{id}})"
        args = "".join(f", {snake(f.name)}" for f in cmd.data if not f.is_identity)
        decide = f"lambda _state: {ref}.decide_{snake(cmd.name)}(_state{args})"
        guarded = checked and self._checks_boundary(getattr(self, "_model", None), agg, cmd)
        routed = f'    @otel.routed("commandRouter", "{cmd.domain}.{cmd.aggregate}.{cmd.name}")'
        if is_create:
            params = "".join(
                f", {id_attr}: str" if f.is_identity else f", {snake(f.name)}: {py_type(f)}" for f in cmd.data
            )
            # a caller-supplied identity is used as is; only an empty one is minted
            id_expr = f"{id_attr} or write.minted_id()" if self._carries_identity(agg) else "write.minted_id()"
            lines = [routed, f"    def run_{snake(cmd.name)}(self{params}) -> str:", f"        _identity = {id_expr}"]
            if guarded:
                return lines + [
                    f'        return write.mutate_checked("{cmd.name}", {subject.format(id="_identity")}, '
                    f'{fold.format(id="_identity")}, {decide}, creates=True, result=_identity)',
                ]
            return lines + [
                f'        return write.create("{cmd.name}", {subject.format(id="_identity")}, '
                f"{ref}.decide_{snake(cmd.name)}({ref}.{cls}({id_attr}=_identity){args}), _identity)",
            ]
        id_param = self._load_id_param(agg, cmd)
        params = f", {id_param}: str" + "".join(
            f", {snake(f.name)}: {py_type(f)}" for f in cmd.data if not f.is_identity
        )
        helper = "mutate_checked" if guarded else "mutate"
        return [
            routed,
            f"    def run_{snake(cmd.name)}(self{params}) -> None:",
            f'        write.{helper}("{cmd.name}", {subject.format(id=id_param)}, {fold.format(id=id_param)}, {decide})',
        ]

    # -- read side: projections + finders -------------------------------------------

    def _projections(self, context: BoundedContext) -> str:
        lines = [
            f'"""Read-side projections for the `{context.name}` context: fold events into MongoDB.',
            "",
            "One collection per read model (`rm_*`, proposal 1001 M12); each row's `_position` is the",
            "position of the last event folded into it, so an event handled again changes nothing.",
            "Each read model is a subscription of the worker with its own cursor (`subscriptions`).",
            'Rebuild one by dropping its collection and its cursor, then restarting the worker."""',
            "",
            "from __future__ import annotations",
            "",
            "from shared import keyed",
            "from shared.events import decoded",
            "from shared.mongo import " + self._mongo_imports(context),
            *(["from shared.query import sort_value"] if any(self._esdb_sort_keys(context, rm) for rm in context.read_models) else []),
            f"from {context.name} import domain",
            "",
        ]
        for rm in context.read_models:
            lines.append(f'{self._collection_const(rm)} = "{self._rm_table(rm)}"')
        for rm in context.read_models:
            search = self._searched(context, rm)
            if search is not None:
                lines.append(f"{self._search_const(rm)} = {q0008._literal(search)}")
        lines += ["", "", "def prepare() -> None:", '    """The indexes of this context\'s read models, and the derived fields older rows lack."""']
        for rm in context.read_models:
            coll = self._collection_const(rm)
            indexes = [f'("{rm.primary_key()}", {{"unique": True}})']
            indexes += [f'("{field}", {{}})' for field in q0008.index_fields(context.queries, rm)]
            order = self._esdb_store_order(context, rm)
            key_attrs = order.get(rm.primary_key()) or [rm.primary_key()]
            for attrs in order.values():
                # the page's sort, then the key's own sort as the page breaks ties: Mongo walks the index
                index = [*attrs, *(a for a in key_attrs if a not in attrs)]
                indexes.append("([" + ", ".join(f'("{a}", 1)' for a in index) + "], {})")
            search = self._searched(context, rm)
            if search is not None:
                indexes.append("(WORDS, {})")
                if search.get("branches"):
                    indexes.append("(BRANCH, {})")
            lines.append(f"    ensure_indexes(get_db()[{coll}], [{', '.join(indexes)}])")
            sorts = self._esdb_sort_keys(context, rm)
            if sorts:
                lines.append(f"    sort_missing(get_db()[{coll}], {q0008._literal(sorts)})")
            if search is not None:
                lines.append(f'    index_missing(get_db()[{coll}], "{rm.primary_key()}", {self._search_const(rm)})')
                lines.append(f"    reconcile_words(get_db()[{coll}])")
        for rm in context.read_models:
            lines += ["", ""] + self._projection_fn(context, rm)
            lines += ["", ""] + self._key_fn(context, rm)
        if not any("delete(rows" in line for line in lines):
            lines = [line.replace(" delete,", "") if line.startswith("from shared.mongo import ") else line
                     for line in lines]
        return _file(lines)

    def _key_fn(self, context: BoundedContext, rm: ReadModel) -> list[str]:
        """The row an event folds into, so the worker folds rows side by side and one row in order;
        an event the read model does not fold is skipped."""
        lines = [
            f"def key_{snake(rm.name)}(event):",
            '    """The row this event folds into, or keyed.SKIP for an event this read model ignores."""',
        ]
        for aggregate in context.aggregates:
            by_key: dict[str, list[str]] = {}
            for e in aggregate.events:
                if any(p.event == e.name for p in rm.projections):
                    by_key.setdefault(self._row_key(rm, aggregate, e, "decoded(event)"), []).append(self._event_const(e))
            for expr, names in by_key.items():
                types = ", ".join(f"domain.{n}" for n in names)
                lines.append(f"    if event.type in ({types},):")
                lines.append(f"        return {expr}")
        return lines + ["    return keyed.SKIP"]

    def _row_key(self, rm: ReadModel, agg: Aggregate, event: Event, data: str) -> str:
        """The row an event folds into: the read model's key when the event carries it (a row per
        entry of one subject), else the subject's identity."""
        pk = rm.primary_key()
        field = pk if event.data.has(pk) else agg.identity_field
        return f'{data}.get("{self._payload_key(field)}")'

    def _mongo_imports(self, context: BoundedContext) -> str:
        indexed = [self._searched(context, rm) for rm in self._indexed_rms(context)]
        sorted_ = ["sort_missing"] if any(self._esdb_sort_keys(context, rm) for rm in context.read_models) else []
        if not indexed:
            return ", ".join(["delete", "ensure_indexes", "get_db", *sorted_, "upsert"])
        branch = ["BRANCH"] if any(search.get("branches") for search in indexed) else []
        return ", ".join([*branch, "WORDS", "delete", "ensure_indexes", "get_db", "index_missing", "index_words",
                          "reconcile_words", *sorted_, "upsert", "words_of", "write_row_words"])

    def _indexed_rms(self, context: BoundedContext) -> list[ReadModel]:
        return [rm for rm in context.read_models if self._searched(context, rm) is not None]

    def _esdb_sort_keys(self, context: BoundedContext, rm: ReadModel) -> dict[str, str]:
        """Sorted text field -> the hidden field holding its sort copy, so Mongo pages in the
        runtime's order (a text sorts by its sort copy, then by its bytes)."""
        return {name: f"_sort_{name}" for name, kind in q0008.store_sorts(context.queries, rm).items() if kind == "text"}

    def _esdb_store_order(self, context: BoundedContext, rm: ReadModel) -> dict[str, tuple[str, ...]]:
        keys = self._esdb_sort_keys(context, rm)
        return {name: (keys[name], name) if name in keys else (name,) for name in q0008.store_sorts(context.queries, rm)}

    def _projection_fn(self, context: BoundedContext, rm: ReadModel) -> list[str]:
        self._indexing = self._searched(context, rm) is not None
        self._sorting = self._esdb_sort_keys(context, rm)
        lines = [
            f"def project_{snake(rm.name)}(event) -> None:",
            "    data = decoded(event)",
            "    position = event.position",
            f"    rows = get_db()[{self._collection_const(rm)}]",
            "",
        ]
        first = True
        for aggregate in context.aggregates:
            for event in aggregate.events:
                projection = next((p for p in rm.projections if p.event == event.name), None)
                if projection is None:
                    continue
                keyword = "if" if first else "elif"
                first = False
                lines.append(f"    {keyword} event.type == domain.{self._event_const(event)}:")
                lines += self._projection_op(rm, aggregate, event, projection)
        return lines

    def _projection_op(self, rm: ReadModel, agg: Aggregate, event: Event, projection) -> list[str]:
        pk = rm.primary_key()
        id_expr = self._row_key(rm, agg, event, "data")
        op = (projection.rule or "").strip().split(" ")[0].lower() if projection.rule else event.lifecycle.value
        op = {
            "insert": "insert", "update": "update", "delete": "delete",
            "create": "insert", "mutate": "update",
        }.get(op, "update")
        if event.lifecycle.value == "delete" and op != "insert":
            op = "delete"  # a delete-lifecycle event drops the row whatever the prose says, as the family does
        carried = {f.name for f in event.data}
        key = f'{{"{pk}": {id_expr}}}'
        indexing = getattr(self, "_indexing", False)
        if op == "delete":
            if indexing:  # the row's words leave the vocabulary with it
                return [f"        write_row_words(rows, {key}, lambda: delete(rows, {key}, position))"]
            return [f"        delete(rows, {key}, position)"]
        searched_fields = {name for name, _ in q0008.search_fields(rm) or []}
        reindex = indexing and (op == "insert" or bool(searched_fields & carried))
        sets: list[str] = []
        for column in rm.columns:
            if column.name == pk:
                continue
            if column.name in carried:
                payload_key = self._payload_key(column.name)
                sets.append(f'"{column.name}": data.get("{payload_key}", {default_literal(column)}),')
            elif op == "insert":
                sets.append(f'"{column.name}": {default_literal(column)},')
        for name, sort_key in getattr(self, "_sorting", {}).items():
            if name == pk:
                if op == "insert":
                    sets.append(f'"{sort_key}": sort_value({id_expr}),')
            elif name in carried:
                column = rm.columns.field(name)
                sets.append(f'"{sort_key}": sort_value(data.get("{self._payload_key(name)}", {default_literal(column)})),')
            elif op == "insert":
                sets.append(f'"{sort_key}": sort_value({default_literal(rm.columns.field(name))}),')
        lines = ["        row = {", *(f"            {entry}" for entry in sets), "        }"]
        if reindex and op == "insert":  # the words come from the row in hand: one write, no read back
            lines.append(f'        row.update(words_of({self._search_const(rm)}, {{"{pk}": {id_expr}, **row}}))')
        create = ", create=False" if op != "insert" else ""
        if reindex and op == "insert":
            return lines + [f"        write_row_words(rows, {key}, lambda: upsert(rows, {key}, row, position))"]
        if reindex and op != "insert":
            return lines + [f"        if upsert(rows, {key}, row, position{create}):",
                            f'            index_words(rows, "{pk}", {id_expr}, {self._search_const(rm)})']
        return lines + [f"        upsert(rows, {key}, row, position{create})"]

    def _finders(self, context: BoundedContext) -> str:
        used = sorted({
            self._collection_const(context.read_model(q.read_model))
            for q in context.queries
            if context.read_model(q.read_model)
        })
        lines = [
            '"""Query helpers over the read-model collections. Row keys are the app\'s own',
            'naming (what `/_dev/catalog` advertises as the read-model columns)."""',
            "",
            "from __future__ import annotations",
            "",
            "from shared.mongo import Rows, get_db" if context.queries else "from shared.mongo import get_db",
            *(["from shared.query import run_store"] if context.queries else []),
            *([f"from {context.name}.projections import {', '.join(used)}"] if used else []),
            "",
            "# Mongo bookkeeping (_id), the row's event position, the words and sort copies stay internal.",
            "_INTERNAL = " + q0008._literal({"_id": 0, "_position": 0, "_words": 0, "_branch": 0, "_spellings": 0, **{
                key: 0 for rm in context.read_models for key in self._esdb_sort_keys(context, rm).values()}}),
        ]
        self._finder_context = context
        for query in context.queries:
            rm = context.read_model(query.read_model)
            if rm is None:
                continue
            lines += ["", ""] + self._finder_fn(query, rm)
        return _file(lines)

    def _finder_fn(self, query, rm: ReadModel) -> list[str]:
        coll = self._collection_const(rm)
        search = q0008.searched([query], rm)
        branches = ", branches=True" if search and search.get("branches") else ""
        fn = snake(query.name)
        # 0008: the runtime filters, sorts and pages the rows the same way on every store
        const = self._spec_const(query)
        return q0008.spec_source(query, rm, const) + [
            "",
            "",
            f"def {fn}(query: dict[str, list[str]]) -> tuple[int, dict]:",
            f"    rows = Rows(get_db()[{coll}], _INTERNAL{branches}, order={q0008._literal(self._esdb_store_order(self._finder_context, rm))})",
            f"    return run_store({const}, rows, query)",
        ]

    # -- HTTP edge ---------------------------------------------------------------

    def _views(self, context: BoundedContext) -> str:
        lines = [
            '"""HTTP edge for the `' + context.name + "` context — the uniform domain surface (0004 §1).",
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
            "import json",
            "",
            "from django.http import HttpResponse, JsonResponse",
            "from django.views.decorators.csrf import csrf_exempt",
            "from django.views.decorators.http import require_http_methods",
            "",
            "from shared import inputs, otel",
            *(["from shared.query import QueryRefusal, answered"] if context.queries else []),
            "from shared.errors import to_http",
            "from shared.runtime import get_app",
            *([f"from {context.name} import finders"] if context.read_models else []),
            "",
            t.VIEWS_HELPERS,
            "",
            "",
            "# --- commands -------------------------------------------------------------",
        ]
        for aggregate in context.aggregates:
            create = aggregate.create_command()
            for cmd in aggregate.commands:
                lines += ["", ""] + self._command_view(cmd, cmd is create)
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
            '"""Policies (proposal 1001 M10): stateless reactions. Whenever their event occurs they send',
            "the follow-up command through the application service. Each is a subscription of the",
            "worker with its own cursor. A domain refusal is final and logged; a lost race or any other",
            "failure raises, so the worker retries the event or halts on it. The command runs",
            "`caused_by` its event: handled again after a crash, a create finds the subject it minted",
            'taken by itself and a mutate finds its event on the subject, so neither repeats."""',
            "",
            "from __future__ import annotations",
            "",
            "from shared import keyed, reaction",
            "from shared.errors import is_refusal",
            "from shared.events import decoded",
            "from shared.runtime import get_app",
        ]
        handle_contexts = sorted({p.handle_context for p in self._resolvable_policies(model)})
        for context in handle_contexts:
            lines.append(self._module_import(context, "domain", refs[context]))
        for policy in self._resolvable_policies(model):
            lines += ["", ""] + self._policy_fn(model, policy, refs)
        return _file(lines)

    def _policy_fn(self, model: Model, policy: Policy, refs: dict[str, str]) -> list[str]:
        handle = model.aggregate(policy.handle_context, policy.handle_aggregate)
        emit = model.aggregate(policy.emit_context, policy.emit_aggregate)
        command = next(c for c in emit.commands if c.name == policy.emit_command)
        event = handle.event(policy.handle_event)
        ref = refs[policy.handle_context]
        is_create = command is emit.create_command()

        source_id = f'str(data.get("{self._payload_key(handle.identity_field)}", ""))'
        # A declared mapping (proposal 0005) wins per field; the rest falls back to the
        # convention below, which is what that proposal documents as the default.
        mapping = parse_mapping(policy.mapping) if policy.mapping else {}

        args = []
        target = None  # the id the command acts on; None while the create mints one per event
        if not is_create:
            args.append(source_id)
            target = source_id
        for field in command.data:
            if field.name in mapping:
                # Mirror the fallback's accessor, defaults included: a payload is an untyped dict.
                resolve = lambda name, f=field: (  # noqa: E731
                    f'data.get("{self._payload_key(name)}", {default_literal(f)})'
                )
                value = coerce_payload(field, compile_to_python(mapping[field.name], resolve)[0])
                # a mapped target identity of a mutate names the aggregate to load, not a data arg
                if field.is_identity and not is_create:
                    args[0] = value
                else:
                    args.append(value)
                if field.is_identity:
                    target = value
                continue
            if field.is_identity:
                # a policy-minted create inherits the source aggregate's id (usage.id = job.id)
                if is_create:
                    args.append(source_id)
                    target = source_id
                continue
            if snake(field.name) == snake(f"{policy.handle_aggregate}-id"):
                args.append(source_id)
            elif event.data.has(field.name):
                key = self._payload_key(field.name)
                args.append(coerce_payload(field, f'data.get("{key}", {default_literal(field)})'))
            else:
                args.append(default_literal(field))

        lane = self._policy_lane(command, target, "event.subject")
        sid = s0000.policy_id(policy.name)
        return [
            f"def on_{snake(policy.name)}(event) -> None:",
            f"    if event.type != {ref}.{self._event_const(event)}:",
            "        return",
            "    data = decoded(event)",
            "    try:",
            f'        with reaction.caused_by(reaction.causation_id("{sid}", event.id, 0)):',
            f"            get_app().run_{snake(command.name)}({', '.join(args)})",
            "    except Exception as error:",
            "        if not is_refusal(error):",
            "            raise",
            f'        print(f"policy {policy.name}: {command.name} {{reaction.causation_id(\'{sid}\', event.id, 0)}} "',
            '              f"refused ({error})", flush=True)',
            "",
            "",
            f"def key_{snake(policy.name)}(event):",
            *lane[:1],
            f"    if event.type != {ref}.{self._event_const(event)}:",
            "        return keyed.SKIP",
            *([] if target is None else ["    data = decoded(event)"]),
            *lane[1:],
        ]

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
        return roles.fill(roles.COMPOSE_HEAD, kind=self.store["kind"]) + "\n".join(services) + roles.COMPOSE_TAIL

    def _command_args(self, model: Model, cmd: Command, data: str = "data") -> str:
        agg = model.aggregate(cmd.bounded_context, cmd.aggregate)
        is_create = cmd is agg.create_command()
        args = []
        if not is_create:
            args.append(f'str({data}.get("{agg.identity_field}", ""))')
        for field in cmd.data:
            if field.is_identity:
                if is_create:
                    args.append(f'str({data}.get("{field.name}", ""))')
                continue
            args.append(coerce_payload(field, f'{data}.get("{field.name}", {default_literal(field)})'))
        return ", ".join(args)

    def _workers_module(self, model: Model) -> str:
        senders = [
            f'    "{cmd.name}": lambda app, data: app.run_{snake(cmd.name)}({self._command_args(model, cmd)}),'
            for cmd in p0006.emitted_commands(model)
        ]
        names = [f'    "{e.type}": "{e.name}",' for a in model.aggregates() for e in a.events]
        lines = [
            "from process_managers import DEFINITIONS as PROCESS_MANAGERS" if p0006.active(model) else "PROCESS_MANAGERS: list = []",
            *self._handler_imports(model),
        ]
        imports = sorted(lines, key=lambda line: not line.startswith("from "))  # imports before stand-ins
        return roles.fill(t.WORKERS, imports="\n".join(imports), senders="\n".join(senders), names="\n".join(names),
                          ids=self._worker_ids(model))

    def _shapes(self, model: Model) -> str:
        """Event type -> payload key -> JSON type of every declared field (1002 §15)."""
        shapes = {}
        for aggregate in model.aggregates():
            for event in aggregate.events:
                shapes[event.type] = {self._payload_key(f.name): self._shape(f) for f in event.data}
        return json.dumps(shapes, indent=4, sort_keys=True)

    def _shape(self, field) -> str | dict:
        """A field's JSON type, with the declared items of an array and properties of an object."""
        if field.json_type == "array" and field.element is not None:
            return {"type": "array", "items": self._shape(field.element)}
        if field.json_type == "object" and field.nested:
            return {"type": "object", "properties": {self._payload_key(f.name): self._shape(f) for f in field.nested}}
        return field.json_type

    def _ensure_indexes(self, model: Model, indent: str) -> str:
        """The read models' index calls, one per context, for the boot and worker commands."""
        refs = self._projection_refs(model)
        contexts = [c for c in model.bounded_contexts if c.read_models]
        lines = []
        for context in contexts:
            ref = refs[context.name]
            lines.append(f"{indent}{self._module_import(context.name, 'projections', ref)}")
            lines.append(f"{indent}app.at_boot({ref}.prepare)")
        return "\n".join(lines)

    def _boot_command(self, model: Model) -> str:
        return roles.fill(roles.BOOT_COMMAND, ensure_indexes=self._ensure_indexes(model, " " * 8))

    def _worker_command(self, model: Model) -> str:
        refs = self._projection_refs(model)
        policies = self._resolvable_policies(model)
        imports, subs = [], []
        for context in model.bounded_contexts:
            if not context.read_models:
                continue
            ref = refs[context.name]
            imports.append(self._module_import(context.name, "projections", ref))
            for rm in context.read_models:
                types = sorted({e.type for a in context.aggregates for e in a.events if rm.projects_event(e.name)})
                subs.append(f'    feed.Subscription("{s0000.read_model_id(rm.name)}", frozenset({types!r}), '
                            f"{ref}.project_{snake(rm.name)}, {ref}.key_{snake(rm.name)}),")
        if policies:
            imports.append("import policies")
        for policy in policies:
            handle = model.aggregate(policy.handle_context, policy.handle_aggregate)
            event = handle.event(policy.handle_event)
            subs.append(f'    feed.Subscription("{s0000.policy_id(policy.name)}", frozenset({[event.type]!r}), '
                        f"policies.on_{snake(policy.name)}, policies.key_{snake(policy.name)}),")
        workers = bool(self._worker_names(model)) or bool(p0006.active(model))
        if workers:
            imports.append("from shared import workers")
            subs.append("    *workers.SUBSCRIPTIONS,")
        return roles.fill(roles.WORKER_COMMAND, imports="\n".join(imports), subscriptions="\n".join(subs),
                          ticks="[workers]" if p0006.active(model) else "[]",
                          ensure_indexes=self._ensure_indexes(model, " " * 12))

    def _cursor_module(self, model: Model) -> str:
        policies = self._resolvable_policies(model)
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
            'the management commands (`boot`, `worker`, `ops`) and the dev window (0004)."""',
            "",
            "from __future__ import annotations",
            "",
            "import os",
            "",
            'SECRET_KEY = os.environ.get("SECRET_KEY", "dev-insecure-key-do-not-use-in-production")',
            'DEBUG = os.environ.get("APP_DEBUG", "1") == "1"',
            'ALLOWED_HOSTS = ["*"]',
            "",
            "INSTALLED_APPS = [",
            installed,
            "]",
            "",
            "# CORS for the domain console (0004 §5); every unanswered error a JSON 500 (1001 M4).",
            "MIDDLEWARE = [",
            '    "shared.otel.Tracing",',
            '    "shared.cors.CorsMiddleware",',
            '    "shared.errors.JsonErrors",',
            "]",
            "",
            'ROOT_URLCONF = "config.urls"',
            'WSGI_APPLICATION = "config.wsgi.application"',
            "",
            "DATABASES: dict = {}",
            "",
            "USE_TZ = True",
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
            '"""Dev-only window onto the app for an external domain console (0004): the model',
            "catalog, the authoring BPMN, and the newest events. Not part of the domain API: gate",
            'it out of production."""',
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
            "# CloudEvents event type -> (aggregate name, ESDM event name) for the 0004 rows",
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
        aggregate = model.aggregate(feature.bounded_context, feature.aggregate)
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
                f"{self._data_literal(event.data, example.data)}),",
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
        args = ["state"]
        for field in cmd.data:
            if field.is_identity:
                continue
            args.append(_py_literal(data.get(field.name, self._zero_value(field))))
        return f"domain.{self._aggregate_module(aggregate)}.decide_{snake(cmd.name)}({', '.join(args)})"

    def _data_literal(self, fields, data: dict) -> str:
        parts = []
        for field in fields:
            value = data.get(field.name, self._zero_value(field))
            parts.append(f'"{self._payload_key(field.name)}": {_py_literal(value)}')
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
            "One image, `APP_ROLE` picks the role: `api` (HTTP: commands, queries, `/health`,",
            "`/_dev/*`), `worker` (subscriptions and the process engine, no HTTP) or `all` (both, for",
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
            "curl -s localhost:8080/health",
            "```",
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
            "The app serves the **domain-console contract** (esdm-extensions 0004) in dev:",
            "`GET /_dev/catalog`, `GET /_dev/bpmn` and `GET /_dev/events`, plus permissive CORS.",
            "Point the stack-agnostic **esdm-vue-reader** viewer at `http://localhost:8080`.",
        ])


class DjangoEventSourcingAdapter(DjangoAppAdapter):
    """Events in PostgreSQL (`eventstore` table), everything else in MongoDB."""

    store = stores.POSTGRES


class DjangoEventSourcingDbAdapter(DjangoAppAdapter):
    """Events in EventSourcingDB, everything else in MongoDB."""

    store = stores.ESDB


def feel_guard(when: str, receiver: str = "self") -> tuple[str, str, list[str]]:
    """Compile a FEEL guard to (python-expr that holds when the guard refuses, human
    requirement, prelude lines).

    Temporal niladics compare as ISO strings — lexicographic order == date order,
    and the model's date fields are ISO strings on every stack (C4)."""
    from ...feel import compile_to_python, parse

    expr, uses_today, uses_now = compile_to_python({"t": "not", "e": parse(when)}, lambda name: f"{receiver}.{snake(name)}")
    prelude: list[str] = []
    if uses_today or uses_now:
        prelude.append("import datetime as _dt")
    if uses_today:
        prelude.append("today = _dt.date.today().isoformat()")
    if uses_now:
        prelude.append("now = _dt.datetime.now(_dt.timezone.utc).isoformat()")
    return expr, when, prelude
