#!/usr/bin/env python3
"""C4 conformance runner for the django targets — implements the runner contract in
../esdm-extensions/conformance/README.md: generate own targets from the canonical
model, boot, execute the scenario, normalize, compare against the golden answers.

Usage: scripts/conformance_c4.py <app> [--keep] [--skip-gen] [--only <target>] [--server gunicorn|granian] [--port-base N]
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conformance_rules import canonical, capture, compare, normalize, rows_of  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SPEC = Path(os.environ.get("ESDM_EXTENSIONS") or subprocess.run([REPO / "scripts" / "spec-pin.sh"], capture_output=True, text=True).stdout.strip()
            or REPO.parent / "esdm-extensions-pin" / "v0.3.1" / "esdm-extensions")
# scenario models are relative to the spec folder's parent
WS = SPEC.parent
EXT = Path(os.environ.get("C4_DIR") or SPEC / "conformance")
WORK = REPO / ".c4work"

TARGETS = {
    "python-postgres": {"target": "django-eventsourcing-postgres", "slug": "python-postgres", "port": 18130, "mock": 18134},
    "python-esdb": {"target": "django-eventsourcingdb", "slug": "python-esdb", "port": 18131, "mock": 18135},
}
WEBHOOK_SECRET = "c4-webhook-secret"
OUTBOUND_KEY = "c4-outbound-key"
MOCK_INTERNAL = 9000
# The outbound mock (0010 §5): every first call to a path answers 500, later ones 200.
MOCK_SOURCE = r'''
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROUTES = json.loads(sys.argv[1])
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 9000
calls = {}

def split(path):
    path = path.strip("/")
    system, _, rest = path.removeprefix("mock/").partition("/")
    return system, rest

class Mock(BaseHTTPRequestHandler):
    def _answer(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        system, rest = split(self.path)
        if rest != "calls":
            return self._call()
        seen = [c for c in calls.values() if c["system"] == system]
        last = max(seen, key=lambda c: c["order"]) if seen else None
        self._answer(200, {"capability": last["capability"] if last else None,
                           "attempts": last["attempts"] if last else 0})

    def _call(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        system, rest = split(self.path)
        capability = next((r["capability"] for r in ROUTES.get(system, [])
                           if r["method"] == self.command and r["path"].strip("/") == rest), None)
        if capability is None:
            return self._answer(404, {})
        entry = calls.setdefault((system, capability), {"system": system, "capability": capability, "attempts": 0})
        entry["attempts"] += 1
        entry["order"] = sum(c["attempts"] for c in calls.values())
        self._answer(500 if entry["attempts"] == 1 else 200, {"ok": entry["attempts"] > 1})

    do_POST = do_PUT = do_PATCH = do_DELETE = _call

    def log_message(self, *args):
        pass

ThreadingHTTPServer(("0.0.0.0", PORT), Mock).serve_forever()
'''
API_INTERNAL = 8000
READY_TIMEOUT = 600
CONVERGE_TIMEOUT = 90
# equal reads end the wait; an empty list has to stay empty longer, its row may still be on the way
REPEATS, REPEATS_WHILE_EMPTY = 2, 10


def log(msg: str) -> None:
    print(f"[c4:{REPO.name}] {msg}", flush=True)


def sh(cmd, cwd=None, env=None) -> None:
    subprocess.run(cmd if isinstance(cmd, list) else shlex.split(cmd), cwd=cwd,
                   env={**os.environ, **(env or {})}, check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def http(port, method, path, body=None, headers=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw, status = r.read(), r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    try:
        return status, json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return status, raw.decode(errors="replace")


def resolve(value, captures):
    if isinstance(value, str):
        for k, v in captures.items():
            value = value.replace(f"${k}", v)
        return value
    if isinstance(value, dict):
        return {k: resolve(v, captures) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, captures) for v in value]
    return value


def has_rows(step, rows, captures) -> bool:
    """Enough rows, and one of them with all values of `row_has`."""
    wanted = resolve(step.get("row_has", {}), captures)
    return len(rows) >= step.get("min_rows", 1) and (
        not wanted or any(all(name in row and row[name] == value for name, value in wanted.items()) for row in rows))


def run_steps(port, steps):
    """The scenario's steps in order; also the names of polled steps whose rows never came, as
    every later step and checkpoint would compare against the wrong state."""
    captures, out, stalled = {}, [], []
    for step in steps:
        if "get" in step:
            deadline = time.time() + step.get("poll_timeout", 45)
            while True:
                status, resp = http(port, "GET", resolve(step["get"], captures))
                ok = has_rows(step, rows_of(resp), captures)
                if not step.get("poll") or ok:
                    break
                if time.time() > deadline:
                    stalled.append(step["name"])
                    log(f"FAIL: step {step['name']} polled {step.get('poll_timeout', 45)}s for "
                        f"{step.get('min_rows', 1)} rows{' with ' + json.dumps(step['row_has']) if 'row_has' in step else ''} "
                        f"and saw {len(rows_of(resp))}")
                    break
                time.sleep(1.0)
            captures = capture(captures, step, resp)
            out.append({"step": step["name"], "endpoint": f"GET {step['get']}", "status": status, "body": resp})
            continue
        body = resolve(step.get("body"), captures)
        status, resp = http(port, "POST", step["post"], body)
        captures = capture(captures, step, resp)
        out.append({"step": step["name"], "endpoint": f"POST {step['post']}", "status": status, "body": resp})
    return out, captures, stalled


def read_checkpoints(port, checkpoints, captures, mock_port=None):
    out = []
    for cp in checkpoints:
        path = resolve(cp["get"], captures)
        if path.startswith("mock/") and mock_port is not None:
            status, resp = http(mock_port, "GET", path)
        else:
            status, resp = http(port, "GET", path)
        out.append({"checkpoint": cp["name"], "endpoint": f"GET {cp['get']}", "status": status, "body": resp})
    return out


def signature_header(scenario, path):
    """The header name an inbound route checks, from the scenario's wiring files."""
    wiring = scenario.get("wiring")
    if wiring:
        for doc_path in sorted((WS / wiring / "inbound").glob("*.yaml")):
            doc = yaml.safe_load(doc_path.read_text()) or {}
            for route in (doc.get("routes") or {}).values():
                if str(route.get("path", "")).strip("/") == path.strip("/"):
                    return (route.get("token") or {}).get("header") or "Authorization"
    return "X-Signature"


def satisfied(cp, status, body):
    """The scenario's own expectation of a checkpoint (expect / contains / count), if it has one."""
    if "expect" in cp:
        want = cp["expect"]
        if isinstance(want, int):
            return status == want
        return isinstance(body, dict) and all(body.get(k) == v for k, v in want.items())
    if "contains" in cp:
        return cp["contains"] in json.dumps(body)
    if "count" in cp:
        return isinstance(body, list) and len(body) == cp["count"]
    return True


def run_sequential(port, scenario, captures, mock_port):
    """Checkpoints that POST change state, so they run once, in order; each GET is re-read until
    it is stable and meets its expectation (or the converge timeout passes)."""
    out, misses = [], []
    for cp in scenario["checkpoints"]:
        if "post" in cp:
            body = resolve(cp.get("body"), captures)
            raw = json.dumps(body).encode()
            headers = {}
            if cp.get("signed"):
                digest = hmac.new(WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
                headers[signature_header(scenario, cp["post"])] = digest
            status, resp = http(port, "POST", cp["post"], body, headers)
            out.append({"checkpoint": cp["name"], "endpoint": f"POST {cp['post']}", "status": status, "body": resp})
        else:
            deadline, last = time.time() + CONVERGE_TIMEOUT, None
            while True:
                record = read_checkpoints(port, [cp], captures, mock_port)[0]
                snap = canonical(record)
                if (snap == last and satisfied(cp, record["status"], record["body"])) or time.time() > deadline:
                    break
                last = snap
                time.sleep(1.0)
            out.append(record)
        if not satisfied(cp, out[-1]["status"], out[-1]["body"]):
            misses.append(cp["name"])
    return out, misses


def _is_empty_list(body) -> bool:
    return (isinstance(body, list) or isinstance(body, dict) and isinstance(body.get("items"), list)) and not rows_of(body)


def converge(port, checkpoints, captures, mock_port=None):
    """The checkpoints once they settle; None when they never do."""
    repeats, last, deadline = 0, None, time.time() + CONVERGE_TIMEOUT
    while time.time() < deadline:
        records = read_checkpoints(port, checkpoints, captures, mock_port)
        snap = canonical(records)
        repeats, last = (repeats + 1 if snap == last else 0), snap
        if repeats >= (REPEATS_WHILE_EMPTY if any(_is_empty_list(r["body"]) for r in records) else REPEATS):
            return records
        time.sleep(1.0)
    log(f"FAIL: checkpoints did not stabilize in {CONVERGE_TIMEOUT}s")
    return None


def load_unsorted(model_dir: Path) -> set[str]:
    """The queries that declare no `sort`: their `items` are a set, compared sorted (0008)."""
    out = set()
    for path in sorted(model_dir.glob("*.y*ml")):
        for doc in yaml.safe_load_all(path.read_text()):
            if isinstance(doc, dict) and doc.get("kind") == "query":
                props = ((doc.get("parameters") or {}).get("properties")) or {}
                if "sort" not in props:
                    out.add(f"{(doc.get('scope') or {}).get('boundedContext')}/{doc.get('name')}")
    return out


def normalize_all(steps, checkpoints, captures, unsorted):
    def one(record):
        path = record["endpoint"].split(" ", 1)[-1].split("?")[0]
        return {**record, "body": normalize(record["endpoint"], path not in unsorted, captures, record["body"])}

    return {"steps": [one(r) for r in steps], "checkpoints": [one(r) for r in checkpoints]}


def observations(run) -> list[dict]:
    return [{"kind": kind, "key": f"{record['endpoint']}#{record[kind]}", "status": record["status"], "body": record["body"]}
            for kind in ("step", "checkpoint") for record in run[kind + "s"]]


def outbound_routes(scenario) -> dict:
    """system -> [{method, path, capability}] of the wiring's outbound calls, for the mock."""
    out = {}
    wiring = scenario.get("wiring")
    if not wiring:
        return out
    for doc_path in sorted((WS / wiring / "outbound").glob("*.yaml")):
        if doc_path.name.count(".") > 1:
            continue
        doc = yaml.safe_load(doc_path.read_text()) or {}
        out[doc.get("system", doc_path.stem)] = [
            {"method": str(c.get("method", "POST")).upper(), "path": str(c.get("path", "/")), "capability": name}
            for name, c in (doc.get("calls") or {}).items()
        ]
    return out


def mock_env(scenario) -> dict:
    env = {}
    wiring = scenario.get("wiring")
    if not wiring:
        return env
    for doc_path in sorted((WS / wiring / "outbound").glob("*.yaml")):
        doc = yaml.safe_load(doc_path.read_text()) or {}
        system = doc.get("system", doc_path.stem)
        url = f"http://mock:{MOCK_INTERNAL}/{system}"
        env[f"{re.sub(r'[^A-Za-z0-9]', '_', system).upper()}_BASE_URL"] = url
        declared = re.fullmatch(r"\$\{([A-Z0-9_]+)\}", str(doc.get("base-url", "")))
        if declared:
            env[declared.group(1)] = url
        if (doc.get("auth") or {}).get("env"):
            env[doc["auth"]["env"]] = OUTBOUND_KEY
    for doc_path in sorted((WS / wiring / "inbound").glob("*.yaml")):
        doc = yaml.safe_load(doc_path.read_text()) or {}
        for route in (doc.get("routes") or {}).values():
            if (route.get("token") or {}).get("env"):
                env[route["token"]["env"]] = WEBHOOK_SECRET
    return env


def merged_compose(folder: Path, project: str) -> dict:
    """Both compose files of an app as `docker compose` merges them, with every variable filled in."""
    out = subprocess.run(["docker", "compose", "-p", project, "-f", str(folder / "compose.yaml"), "-f", str(folder / "compose.override.yaml"),
                          "config", "--format", "json"], capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"docker compose config: {out.stderr}")
    return json.loads(out.stdout)


def run_compose(emitted: dict, api_port: int, mock_port: int, scenario: dict, mock_file: Path) -> dict:
    """The compose file a run boots: of the app only the api has a port, and both roles call the mock."""
    compose = copy.deepcopy(emitted)
    for name, service in compose["services"].items():
        if name == "api":
            service["ports"] = [f"127.0.0.1:{api_port}:{API_INTERNAL}"]
        else:
            service.pop("ports", None)
    if not scenario.get("wiring"):
        return compose
    # outbound calls run in the worker, inbound tokens are checked in the api
    for role in ("api", "worker"):
        compose["services"][role]["environment"] |= mock_env(scenario)
    compose["services"]["mock"] = {
        "image": "python:3.12-alpine",
        "command": ["python", "/c4/c4mock.py", json.dumps(outbound_routes(scenario))],
        "volumes": [f"{mock_file}:/c4/c4mock.py:ro"],
        "ports": [f"127.0.0.1:{mock_port}:{MOCK_INTERNAL}"],
    }
    return compose


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("app")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--skip-gen", action="store_true")
    ap.add_argument("--only", choices=sorted(TARGETS), help="run one target only")
    ap.add_argument("--server", choices=["gunicorn", "granian"], help="web server of the emitted app (generator default otherwise)")
    ap.add_argument("--stack-prefix", default=f"c4-{REPO.name}-", help="compose project name prefix")
    ap.add_argument("--port-base", type=int, help="api ports base, base+1 and mock ports base+4, base+5 instead of the fixed ones")
    args = ap.parse_args()

    scenario = yaml.safe_load((EXT / "scenarios" / f"{args.app}.yaml").read_text())
    registry = (yaml.safe_load((EXT / "registry.yaml").read_text()) or {}).get("divergences") or []
    golden_path = EXT / "golden" / f"{args.app}.observations.json"
    if not golden_path.exists():
        log(f"FAIL no golden file {golden_path}: nothing to compare with")
        return 1
    golden = observations(json.loads(golden_path.read_text()))
    model = WS / scenario["model"]
    unsorted = load_unsorted(model)
    sequential = any("post" in cp for cp in scenario["checkpoints"])
    routes = outbound_routes(scenario)

    exit_code = 0
    for tname, tcfg in TARGETS.items():
        if tname not in scenario["targets"] or (args.only and tname != args.only):
            log(f"{tname}: skipped ({'not in scenario targets' if tname not in scenario['targets'] else '--only'})")
            continue
        appdir = WORK / args.app / tname
        stack = appdir / "generated" / tcfg["slug"]
        run_file = stack / "compose.c4.yaml"
        project = f"{args.stack_prefix}{args.app}-{tname}"
        offset = list(TARGETS).index(tname)
        port = args.port_base + offset if args.port_base else tcfg["port"]
        mock = args.port_base + 4 + offset if args.port_base else tcfg["mock"]
        mock_port = mock if routes else None

        if not args.skip_gen:
            if appdir.exists():
                shutil.rmtree(appdir)
            appdir.mkdir(parents=True)
            log(f"{tname}: generating")
            wiring = f" -w {WS / scenario['wiring']}" if scenario.get("wiring") else ""
            if args.server:
                wiring += f" --server {args.server}"
            sh(f"{shlex.quote(sys.executable)} -m esdm2python.cli generate {appdir} -t {tcfg['target']} -m {model} -o {appdir}/generated{wiring}",
               cwd=REPO, env={"PYTHONPATH": str(REPO / "src")})
            (stack / "c4mock.py").write_text(MOCK_SOURCE)
            compose = run_compose(merged_compose(stack, project), port, mock, scenario, stack / "c4mock.py")
            run_file.write_text(yaml.safe_dump(compose, sort_keys=False))

        try:
            log(f"{tname}: booting on :{port}")
            sh(["docker", "compose", "-p", project, "-f", str(run_file), "down", "-v", "--remove-orphans"])
            sh(["docker", "compose", "-p", project, "-f", str(run_file), "up", "-d", "--build", "--quiet-pull"])
            deadline = time.time() + READY_TIMEOUT
            while time.time() < deadline:
                try:
                    if http(port, "GET", "health/ready")[0] == 200:
                        break
                except Exception:
                    pass
                time.sleep(2)
            else:
                raise RuntimeError(f"{tname}: api not ready in {READY_TIMEOUT}s")
            log(f"{tname}: running scenario")
            steps, captures, stalled = run_steps(port, scenario["steps"])
            misses = [f"step {name}: its poll timed out" for name in stalled]
            if sequential:
                cps, missed = run_sequential(port, scenario, captures, mock_port)
                misses += [f"checkpoint {name} does not meet the scenario's expectation" for name in missed]
            else:
                cps = converge(port, scenario["checkpoints"], captures, mock_port)
                if cps is None:
                    misses.append("checkpoints never became stable")
                    cps = read_checkpoints(port, scenario["checkpoints"], captures, mock_port)
            mine = normalize_all(steps, cps, captures, unsorted)
            (appdir / "observations.json").write_text(json.dumps(mine, indent=2, ensure_ascii=False, default=str))
            for name in misses:
                log(f"{tname}: FAIL {name}")
            told = compare(golden, observations(mine), registry, tname)
            for d in told["divergences"]:
                log(f"{tname}: registered divergence {d['record']} {d['field']}" if d["masked"] else
                    f"{tname}: FAIL {d['record']} {d['field']}: golden={d['golden']} got={d['got']}")
            passed = told["passed"] and not misses
            log(f"{tname}: {'PASS' if passed else 'FAIL'} ({sum(not d['masked'] for d in told['divergences'])} unregistered divergences)")
            exit_code |= 0 if passed else 1
        finally:
            if not args.keep:
                sh(["docker", "compose", "-p", project, "-f", str(run_file), "down", "-v", "--remove-orphans", "--rmi", "local"])
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
