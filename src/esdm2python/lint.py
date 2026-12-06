"""The external model check: `esdm lint` against the canonical ESDM schema. The generator's own
parser is lax on purpose; this gate keeps a model the schema refuses from reaching the adapter."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

_REPO_TOOL = Path(__file__).resolve().parent.parent.parent / "tools" / "esdm"


@dataclass(frozen=True)
class LintFinding:
    rule_id: str
    severity: str
    message: str
    file: str | None
    line: int | None
    column: int | None

    @staticmethod
    def from_raw(raw: dict) -> LintFinding:
        location = raw.get("location") or {}
        return LintFinding(
            str(raw.get("ruleId", "unknown")), str(raw.get("severity", "error")), str(raw.get("message", "")),
            None if location.get("file") is None else str(location["file"]),
            None if location.get("line") is None else int(location["line"]),
            None if location.get("column") is None else int(location["column"]),
        )

    def is_error(self) -> bool:
        return self.severity == "error"

    def location(self) -> str:
        if self.file is None:
            return ""
        return self.file if self.line is None else f"{self.file}:{self.line}:{self.column or 0}"


@dataclass(frozen=True)
class LintResult:
    findings: tuple[LintFinding, ...]

    def errors(self) -> list[LintFinding]:
        return [f for f in self.findings if f.is_error()]

    def warnings(self) -> list[LintFinding]:
        return [f for f in self.findings if not f.is_error()]


def _executable(path: str | Path | None) -> bool:
    return path is not None and os.path.isfile(path) and os.access(path, os.X_OK)


def binary() -> str | None:
    """The `esdm` binary: ESDM_BIN, then the repo's tools/esdm, then PATH."""
    for candidate in (os.environ.get("ESDM_BIN") or None, _REPO_TOOL):
        if _executable(candidate):
            return str(candidate)
    return shutil.which("esdm")


def lint(model_dir: Path) -> LintResult:
    found = binary()
    if found is None:
        raise RuntimeError("esdm binary not found. Install it (https://www.esdm.io/getting-started/installing-esdm/), "
                           "put it at tools/esdm, or set the ESDM_BIN environment variable.")
    done = subprocess.run([found, "lint", "-d", str(model_dir), "--format", "json", "--color", "never"],
                          capture_output=True, text=True)
    try:
        decoded = json.loads(done.stdout.strip() or "[]")
    except json.JSONDecodeError:
        decoded = None
    if not isinstance(decoded, list):
        raise RuntimeError(f"esdm lint did not return parseable JSON (exit {done.returncode}): "
                           f"{(done.stderr.strip() or done.stdout.strip())}")
    return LintResult(tuple(LintFinding.from_raw(raw) for raw in decoded if isinstance(raw, dict)))
