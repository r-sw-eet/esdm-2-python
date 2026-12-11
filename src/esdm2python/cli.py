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

from . import gates, servers
from . import lint as esdm_lint
from .model import Findings, ModelError, read_yaml
from .project import AdapterRegistry

# Every key the family knows, with the keys below it; an option of another generator is not unknown.
_KNOWN = {
    "": ("target", "model", "out", "wiring", "lint", "options"),
    "lint": ("strict",),
    "options": ("appName", "source", "namespace", "basePackage", "rules", "reactions", "server"),
    "options.rules": ("lang",),
}


def _config(app_dir: Path) -> tuple[dict, Findings]:
    """The `esdmgen.yaml` of an app; without the file the flags carry the configuration."""
    file, found = app_dir / "esdmgen.yaml", Findings()
    if not file.exists():
        return {}, found
    try:
        documents = read_yaml(file.read_text(encoding="utf-8"), "esdmgen.yaml")
        if len(documents) > 1:
            raise ModelError("esdmgen.yaml: the file has more than one document")
    except (ModelError, UnicodeDecodeError) as error:
        return {}, Findings([f"core: {error}"])
    config = documents[0] if documents else {}
    for path, keys in _KNOWN.items():
        value: object = config
        for key in filter(None, path.split(".")):
            value = value.get(key) if isinstance(value, dict) else None
        if value is None:
            continue
        if not isinstance(value, dict):
            return {}, Findings([f"core: esdmgen.yaml: `{path}` is not a mapping"])
        found.warnings += [f"core: esdmgen.yaml: nothing reads the key `{f'{path}.' if path else ''}{key}`"
                           for key in value if key not in keys]
    return config, found


def _report(found: Findings, strict: bool) -> bool:
    """Prints every finding as `error <code>: ...` or `warning <code>: ...`; with --strict a warning is an error."""
    errors = [*found.errors, *(found.warnings if strict else [])]
    for warning in [] if strict else found.warnings:
        print(f"  warning {warning}", file=sys.stderr)
    for error in errors:
        print(f"  error {error}", file=sys.stderr)
    return not errors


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


def _stop(why: str) -> int:
    print(f"{why} - aborting before generation.", file=sys.stderr)
    return 1


def _generate(args: argparse.Namespace) -> int:
    app_dir = Path(args.app_dir)
    config, found = _config(app_dir)
    strict = bool(args.strict or (config.get("lint") or {}).get("strict", False))
    if not _report(found, strict):
        return _stop("The configuration breaks a rule")
    registry = AdapterRegistry.with_defaults()
    target = args.target or config.get("target") or registry.all()[0].name()
    model_dir = app_dir / (args.model or config.get("model") or "model")
    out_dir = Path(args.out) if args.out else app_dir / (config.get("out") or "generated")
    by_key = {key: known for known in registry.all() for key in (known.name(), known.slug())}
    if target not in by_key:
        print(f"unknown target {target!r}; known: {', '.join(known.name() for known in registry.all())}", file=sys.stderr)
        return 1
    adapter = by_key[target]

    # --skip-lint skips only the external esdm lint; the generator's own gates below always run
    if not args.skip_lint and not _lint(model_dir, strict):
        return 1

    options = dict(config.get("options") or {})
    wiring = Path(args.wiring) if args.wiring else app_dir / str(config["wiring"]) if config.get("wiring") else None
    try:
        model = gates.read(model_dir, options, wiring)
    except (ModelError, UnicodeDecodeError) as error:
        _report(Findings([f"core: {error}"]), strict)
        return _stop("The model cannot be read")
    if not _report(gates.findings(model), strict):
        return _stop("The model breaks a rule")

    authoring = sorted(app_dir.glob("authoring/*.bpmn"))
    if authoring:
        options["bpmnSource"] = authoring[0].read_text()
    if args.server:
        options["server"] = args.server
    try:
        servers.choose(options)
    except ValueError as error:
        print(f"Option error: {error}", file=sys.stderr)
        return 1

    destination = out_dir / adapter.slug()
    written = adapter.generate(model, options).write_to(destination)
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
    gen.add_argument("-t", "--target", help="adapter target name or slug")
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
