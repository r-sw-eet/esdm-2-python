"""Command-line entry point: `generate` and `targets`.

`generate <app-dir>` reads `<app-dir>/esdmgen.yaml` (keys: target, model, out,
options; `options.server` or `--server` picks the web server), loads the ESDM model,
runs the FEEL gate, and writes the chosen adapter's output to `<out>/<slug>/`. Mirrors
the sibling generators' CLI.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

from .feel import FeelError, parse, validate
from .mapping import parse as parse_mapping
from .mapping import validate as validate_mapping
from .model import Model, create_model, load_directory
from .project import AdapterRegistry
from . import boundaries as b0007
from . import external as x0010
from . import process_managers as p0006
from . import queries as q0008
from . import lint as esdm_lint
from . import servers, statemachine_lint


def _load_config(app_dir: Path) -> dict:
    config_file = app_dir / "esdmgen.yaml"
    if not config_file.exists():
        return {}
    loaded = yaml.safe_load(config_file.read_text())
    return loaded if isinstance(loaded, dict) else {}



def _validate_reaction_mappings(model: Model) -> list[str]:
    """Proposal 0005: a mapping may assign only fields the emitted command declares, must produce
    every required one, and its expressions bind against the handled event's payload."""
    errors: list[str] = []
    for policy in model.policies:
        if not policy.mapping:
            continue
        handled = model.aggregate(policy.handle_context, policy.handle_aggregate)
        emitting = model.aggregate(policy.emit_context, policy.emit_aggregate)
        if handled is None or emitting is None:
            continue
        event = handled.event(policy.handle_event)
        command = next((c for c in emitting.commands if c.name == policy.emit_command), None)
        if event is None or command is None:
            continue

        try:
            mapping = parse_mapping(policy.mapping)
        except FeelError as error:
            errors.append(f"{policy.name}: {error}")
            continue

        declared = [f.name for f in command.data]
        for key in mapping:
            if key not in declared and key != emitting.identity_field:
                shown = ", ".join(declared) or "nothing"
                errors.append(
                    f'{policy.name}: "{key}" is not a field of command "{command.name}" (declared: {shown})'
                )
        for field in command.data:
            if field.required and field.name not in mapping:
                errors.append(
                    f'{policy.name}: required field "{field.name}" of command "{command.name}" '
                    "is not assigned by the mapping"
                )
        errors.extend(
            f"{policy.name}: {error}"
            for error in validate_mapping(mapping, {f.name for f in event.data}, {f.name: f.json_type for f in event.data})
        )

    return errors


def _validate_feel(model: Model) -> list[str]:
    errors: list[str] = []
    for aggregate in model.aggregates():
        sm = aggregate.state_machine
        if sm is None:
            continue
        allowed = {f.name for f in aggregate.state} | {"status"}
        # The arithmetic gate needs the declared types, which the binder never had.
        types = {f.name: f.json_type for f in aggregate.state}
        for admit in sm.admits:
            if not admit.when:
                continue
            try:
                errors.extend(
                    f"{aggregate.name}/{admit.command}: {msg}"
                    for msg in validate(parse(admit.when), allowed, types)
                )
            except FeelError as exc:
                errors.append(f"{aggregate.name}/{admit.command}: {exc}")
    return errors


def _lint(model_dir: Path, strict: bool) -> bool:
    """`esdm lint` as a gate before generation: an invalid model never reaches the adapter."""
    if esdm_lint.binary() is None:
        print("Cannot validate the model: esdm (not found on PATH, ESDM_BIN, or tools/esdm)", file=sys.stderr)
        return False
    print(f"\nLinting model in {model_dir}\n")
    try:
        result = esdm_lint.lint(model_dir)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return False
    for finding in result.findings:
        where = f" ({finding.location()})" if finding.location() else ""
        print(f"  {'error' if finding.is_error() else 'warning'} {finding.message}{where} [{finding.rule_id}]")
    if result.errors():
        print("Model is not valid ESDM - aborting before generation.", file=sys.stderr)
        return False
    if strict and result.warnings():
        print("Lint warnings present and --strict is set - aborting.", file=sys.stderr)
        return False
    if not result.findings:
        print("Model passes esdm lint cleanly.")
    return True


def _generate(args: argparse.Namespace) -> int:
    app_dir = Path(args.app_dir)
    config = _load_config(app_dir)
    registry = AdapterRegistry.with_defaults()

    target = args.target or config.get("target") or registry.all()[0].name()
    model_dir = app_dir / (args.model or config.get("model", "model"))
    out_dir = Path(args.out) if args.out else app_dir / config.get("out", "generated")

    adapter = registry.get(target)
    strict = bool(getattr(args, "strict", False) or (config.get("lint") or {}).get("strict", False))

    # --skip-lint skips only the external esdm lint; the generator's own gates below always run
    if not getattr(args, "skip_lint", False) and not _lint(model_dir, strict):
        return 1

    documents = load_directory(model_dir)
    model = create_model(documents)
    wiring = Path(args.wiring) if getattr(args, "wiring", None) else x0010.wiring_dir(model_dir)
    model.outbound, model.inbound, wiring_errors = x0010.load_wiring(wiring)

    machine_errors, machine_warnings = statemachine_lint.validate(model, strict)
    for warning in machine_warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if machine_errors:
        print("Aggregate state machine errors (proposal 0001):", file=sys.stderr)
        for error in machine_errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    feel_errors = _validate_feel(model)
    if feel_errors:
        print("FEEL guard errors:", file=sys.stderr)
        for error in feel_errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    mapping_errors = _validate_reaction_mappings(model)
    if mapping_errors:
        print("Reaction mapping errors:", file=sys.stderr)
        for error in mapping_errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    gates = [
        ("Query errors (proposals 0008/0009)", q0008.validate(model)),
        ("Consistency boundary errors (proposal 0007)", b0007.validate(model)),
        ("Process manager errors (proposal 0006)", p0006.validate(model)),
        ("External system errors (proposal 0010)", wiring_errors + x0010.validate(model)),
    ]
    for title, errors in gates:
        if errors:
            print(f"{title}:", file=sys.stderr)
            for error in errors:
                print(f"  - {error}", file=sys.stderr)
            return 1
    for warning in b0007.warnings(model) + p0006.warnings(model) + x0010.warnings(model):
        print(f"warning: {warning}", file=sys.stderr)

    options = dict(config.get("options") or {})
    authoring = sorted(app_dir.glob("authoring/*.bpmn"))
    if authoring:
        options["bpmnSource"] = authoring[0].read_text()
    if getattr(args, "server", None):
        options["server"] = args.server
    try:
        servers.choose(options)
    except ValueError as error:
        print(f"Option error: {error}", file=sys.stderr)
        return 1

    project = adapter.generate(model, options)
    destination = out_dir / adapter.slug()
    written = project.write_to(destination)
    for path in sorted(written):
        print(path)
    print(f"{len(written)} files -> {destination}")
    return 0


def _targets(args: argparse.Namespace) -> int:
    adapters = AdapterRegistry.with_defaults().all()
    if args.json:
        print(json.dumps([
            {"name": a.name(), "description": a.description(), "slug": a.slug()} for a in adapters
        ]))
        return 0
    for adapter in adapters:
        print(f"{adapter.name()}\t{adapter.description()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="esdm2python", description="ESDM → Django code generator.")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="generate an app from an ESDM model")
    gen.add_argument("app_dir", help="app directory containing esdmgen.yaml and model/")
    gen.add_argument("-t", "--target", help="adapter target id")
    gen.add_argument("-m", "--model", help="model subdirectory (default: model)")
    gen.add_argument("-o", "--out", help="output directory (default: <app-dir>/generated)")
    gen.add_argument("--strict", action="store_true", help="treat model lint warnings as errors")
    gen.add_argument("--skip-lint", action="store_true",
                     help="skip the external esdm lint (the generator's own gates still run)")
    gen.add_argument("-w", "--wiring", help="external-systems wiring directory (default: next to the model)")
    gen.add_argument("--server", choices=servers.SERVERS,
                     help=f"production web server of the emitted app (default: {servers.DEFAULT})")
    gen.set_defaults(func=_generate)

    tgt = sub.add_parser("targets", help="list registered adapter targets")
    tgt.add_argument("--json", action="store_true", help="output as JSON (name, description, slug)")
    tgt.set_defaults(func=_targets)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
