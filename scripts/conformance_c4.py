#!/usr/bin/env python3
"""C4 conformance runner for the django targets — implements the runner contract in
../esdm-extensions/conformance/README.md: generate own targets from the canonical
model, boot, execute the scenario, normalize, compare against the golden answers.

Usage: scripts/conformance_c4.py <app> [--keep] [--skip-gen] [--only <target>] [--server gunicorn|granian] [--port-base N]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from fnmatch import fnmatch
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
WS = REPO.parent
EXT = WS / "esdm-extensions" / "conformance"
WORK = REPO / ".c4work"

TARGETS = {
    "python": {"target": "django-eventsourcing-postgres", "slug": "python", "port": 18130, "mock": 18134},
    "python-esdb": {"target": "django-eventsourcingdb", "slug": "python-esdb", "port": 18131, "mock": 18135},
}
WEBHOOK_SECRET = "c4-webhook-secret"
MOCK_INTERNAL = 9000
# The outbound mock (0010 §5): every first call to a path answers 500, later ones 200.
MOCK_SOURCE = r'''
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROUTES = json.loads(sys.argv[1])
calls = {}

class Mock(BaseHTTPRequestHandler):
    def _answer(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        system, _, rest = self.path.strip("/").partition("/")
        if rest != "calls":
            return self._answer(404, {})
        seen = [c for c in calls.values() if c["system"] == system]
        last = max(seen, key=lambda c: c["order"]) if seen else None
        self._answer(200, {"capability": last["capability"] if last else None,
                           "attempts": last["attempts"] if last else 0})

    def _call(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        system, _, rest = self.path.strip("/").partition("/")
        capability = next((r["capability"] for r in ROUTES.get(system, [])
                           if r["method"] == self.command and r["path"].strip("/") == rest), rest)
        entry = calls.setdefault((system, capability), {"system": system, "capability": capability, "attempts": 0})
        entry["attempts"] += 1
        entry["order"] = sum(c["attempts"] for c in calls.values())
        self._answer(500 if entry["attempts"] == 1 else 200, {"ok": entry["attempts"] > 1})

    do_POST = do_PUT = do_PATCH = do_DELETE = _call

    def log_message(self, *args):
        pass

ThreadingHTTPServer(("0.0.0.0", 9000), Mock).serve_forever()
'''
API_INTERNAL = 8000
READY_TIMEOUT = 600
CONVERGE_TIMEOUT = 90


def log(msg: str) -> None:
    print(f"[c4:{REPO.name}] {msg}", flush=True)


def sh(cmd, cwd=None, env=None) -> None:
    import os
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


def canonical(v) -> str:
    return json.dumps(v, sort_keys=True, default=str)


def rows_of(resp):
    """The rows of a bare list or of a 0008 envelope, as the oracle reads them."""
    if isinstance(resp, list):
        return resp
    if isinstance(resp, dict) and isinstance(resp.get("items"), list):
        return resp["items"]
    return []


def run_steps(port, steps):
    """The scenario's steps in order; also the names of polled steps whose rows never came, as
    every later step and checkpoint would compare against the wrong state."""
    captures, out, stalled = {}, [], []
    for step in steps:
        if "get" in step:
            deadline = time.time() + step.get("poll_timeout", 45)
            while True:
                status, resp = http(port, "GET", resolve(step["get"], captures))
                ok = len(rows_of(resp)) >= step.get("min_rows", 1)
                if not step.get("poll") or ok:
                    break
                if time.time() > deadline:
                    stalled.append(step["name"])
                    log(f"FAIL: step {step['name']} polled {step.get('poll_timeout', 45)}s for "
                        f"{step.get('min_rows', 1)} rows and saw {len(rows_of(resp))}")
                    break
                time.sleep(1.0)
            if "capture" in step and rows_of(resp):
                field = step.get("capture_field", "id")
                rows = sorted((r for r in rows_of(resp) if isinstance(r, dict)), key=canonical)
                fresh = [r for r in rows if r.get(field) not in captures.values()]
                val = (fresh or rows)[0].get(field)
                if isinstance(val, str):
                    captures[step["capture"]] = val
            out.append({"step": step["name"], "endpoint": f"GET {step['get']}", "status": status, "body": resp})
            continue
        body = resolve(step.get("body"), captures)
        status, resp = http(port, "POST", step["post"], body)
        # a create step without `capture` is masked under its own name, as the oracle does
        if isinstance(resp, dict) and isinstance(resp.get("id"), str):
            if "capture" in step or resp["id"] not in captures.values():
                captures[step.get("capture", step["name"])] = resp["id"]
        out.append({"step": step["name"], "endpoint": f"POST {step['post']}", "status": status, "body": resp})
    return out, captures, stalled


def read_checkpoints(port, checkpoints, captures, mock_port=None):
    out = []
    for cp in checkpoints:
        path = resolve(cp["get"], captures)
        if path.startswith("mock/") and mock_port is not None:
            status, resp = http(mock_port, "GET", path[len("mock/"):])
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


def converge(port, checkpoints, captures, mock_port=None):
    """The checkpoints once three reads a second apart agree; None when they never settle."""
    stable, last, deadline = 0, None, time.time() + CONVERGE_TIMEOUT
    while time.time() < deadline:
        snap = canonical(read_checkpoints(port, checkpoints, captures, mock_port))
        if snap == last:
            stable += 1
            if stable >= 2:
                return read_checkpoints(port, checkpoints, captures, mock_port)
        else:
            stable, last = 0, snap
        time.sleep(1.0)
    log(f"FAIL: checkpoints did not stabilize in {CONVERGE_TIMEOUT}s")
    return None


# 0008 §7: `items` of a query that declares no `sort` are a set, so they are compared sorted.
UNSORTED: set[str] = set()


def load_unsorted(model_dir: Path) -> set[str]:
    out = set()
    for path in sorted(model_dir.glob("*.y*ml")):
        for doc in yaml.safe_load_all(path.read_text()):
            if isinstance(doc, dict) and doc.get("kind") == "query":
                props = ((doc.get("parameters") or {}).get("properties")) or {}
                if "sort" not in props:
                    out.add(f"{(doc.get('scope') or {}).get('boundedContext')}/{doc.get('name')}")
    return out


def set_items(endpoint, body):
    path = endpoint.split(" ", 1)[-1].split("?")[0]
    if isinstance(body, dict) and isinstance(body.get("items"), list) and path in UNSORTED:
        return {**body, "items": sorted(body["items"], key=canonical)}
    return body


SNAKE = re.compile(r"_([a-z0-9])")
camel = lambda s: SNAKE.sub(lambda m: m.group(1).upper(), s)
canon_event = lambda n: n.split(".")[-1].replace("_", "-").lower()


def normalize(value, idmap):
    if isinstance(value, str):
        return idmap.get(value, value)
    if isinstance(value, dict):
        return {camel(k): normalize(v, idmap) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize(v, idmap) for v in value]
    return value


def normalize_all(steps, checkpoints, captures):
    idmap = {v: f"«{k}»" for k, v in captures.items()}
    nsteps = []
    for o in steps:
        body = set_items(o["endpoint"], normalize(o["body"], idmap))
        if isinstance(body, list):
            body = sorted(body, key=canonical)
        nsteps.append({**o, "body": body})
    ncps = []
    for o in checkpoints:
        body = o["body"]
        if o["checkpoint"] == "events" or o["endpoint"] == "GET _dev/events":
            body = [{"aggregate": str(r.get("aggregate", "")).lower(),
                     "aggregateId": idmap.get(r.get("aggregate_id"), r.get("aggregate_id")),
                     "event": canon_event(str(r.get("event", ""))),
                     "playhead": r.get("playhead"),
                     "payload": normalize(r.get("payload"), idmap)}
                    for r in (body if isinstance(body, list) else [])]
        else:
            body = set_items(o["endpoint"], normalize(body, idmap))
            if isinstance(body, list):
                body = sorted(body, key=canonical)
        ncps.append({**o, "body": body})
    return {"steps": nsteps, "checkpoints": ncps}


def flatten(prefix, value):
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            out.update(flatten(f"{prefix}.{k}" if prefix else k, v))
        return out or {prefix: {}}
    if isinstance(value, list):
        out = {}
        for i, v in enumerate(value):
            out.update(flatten(f"{prefix}[{i}]", v))
        return out or {prefix: []}
    return {prefix: value}


def compare(mine, golden, registry, target):
    failures, accepted = [], []
    for kind in ("steps", "checkpoints"):
        name_key = "step" if kind == "steps" else "checkpoint"
        for i, g in enumerate(golden[kind]):
            m = mine[kind][i] if i < len(mine[kind]) else {"status": None, "body": None}
            endpoint = f"{g['endpoint']}#{g[name_key]}"
            fg = flatten("", {"status": g["status"], "body": g["body"]})
            fm = flatten("", {"status": m["status"], "body": m["body"]})
            for field in sorted(set(fg) | set(fm)):
                a, b = fg.get(field, "<absent>"), fm.get(field, "<absent>")
                if a == b:
                    continue
                entry = {"endpoint": endpoint, "field": field, "golden": a, "got": b}
                reg = next((r for r in registry
                            if ("targets" not in r or target in r["targets"])
                            and fnmatch(endpoint, r["endpoint"]) and fnmatch(field, r["field"])), None)
                (accepted if reg else failures).append(entry)
    return failures, accepted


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
    for doc_path in sorted((WS / wiring / "inbound").glob("*.yaml")):
        doc = yaml.safe_load(doc_path.read_text()) or {}
        for route in (doc.get("routes") or {}).values():
            if (route.get("token") or {}).get("env"):
                env[route["token"]["env"]] = WEBHOOK_SECRET
    return env


def main() -> int:
    global UNSORTED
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
    golden = json.loads(golden_path.read_text()) if golden_path.exists() else None
    model = WS / scenario["model"]
    UNSORTED = load_unsorted(model)
    sequential = any("post" in cp for cp in scenario["checkpoints"])
    routes = outbound_routes(scenario)

    exit_code = 0
    for tname, tcfg in TARGETS.items():
        if tname not in scenario["targets"] or (args.only and tname != args.only):
            log(f"{tname}: skipped ({'not in scenario targets' if tname not in scenario['targets'] else '--only'})")
            continue
        appdir = WORK / args.app / tname
        stack = appdir / "generated" / tcfg["slug"]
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
            doc = yaml.safe_load((stack / "compose.yaml").read_text())
            env = mock_env(scenario)
            for name, svc in doc.get("services", {}).items():
                if name == "api":
                    svc["ports"] = [f"127.0.0.1:{port}:{API_INTERNAL}"]
                else:
                    svc.pop("ports", None)
                if env and isinstance(svc.get("environment"), dict) and name in ("api", "worker"):
                    svc["environment"].update(env)
            if routes:
                (stack / "c4mock.py").write_text(MOCK_SOURCE)
                doc["services"]["mock"] = {
                    "image": "python:3.12-alpine",
                    "command": ["python", "/c4/c4mock.py", json.dumps(routes)],
                    "volumes": [f"{stack / 'c4mock.py'}:/c4/c4mock.py:ro"],
                    "ports": [f"127.0.0.1:{mock_port}:{MOCK_INTERNAL}"],
                }
            (stack / "compose.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))

        try:
            log(f"{tname}: booting on :{port}")
            sh(["docker", "compose", "-p", project, "-f", str(stack / "compose.yaml"), "up", "-d", "--build", "--quiet-pull"])
            deadline = time.time() + READY_TIMEOUT
            while time.time() < deadline:
                try:
                    if http(port, "GET", "_dev/catalog")[0] == 200:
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
            mine = normalize_all(steps, cps, captures)
            (appdir / "observations.json").write_text(json.dumps(mine, indent=2, ensure_ascii=False, default=str))
            for name in misses:
                log(f"{tname}: FAIL {name}")
            if golden is None:
                log(f"{tname}: recorded, not compared: no golden (observations in {appdir / 'observations.json'})")
                exit_code |= 1 if misses else 0
                continue
            failures, accepted = compare(mine, golden, registry, tname)
            for d in accepted:
                log(f"{tname}: registered divergence {d['endpoint']} {d['field']}")
            for d in failures:
                log(f"{tname}: FAIL {d['endpoint']} {d['field']}: golden={d['golden']!r} got={d['got']!r}")
            failed = failures or misses
            log(f"{tname}: {'PASS' if not failed else f'FAIL ({len(failures)} unregistered divergences)'}")
            exit_code |= 1 if failed else 0
        finally:
            if not args.keep:
                sh(["docker", "compose", "-p", project, "-f", str(stack / "compose.yaml"), "down", "-v", "--remove-orphans", "--rmi", "local"])
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
