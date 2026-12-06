"""The search example as it runs: its compose stack boots (the api role's probe and indexes,
the worker role), companies are listed and renamed over HTTP, the real projection
path writes the read model, and every search answers what the runtime answers over the rows
those commands made; then a crashed worker comes back. Caught:
a worker that started before the migrations and died for good, so nothing was projected, and an
observer whose rename fold failed on the words a row already stored.
Needs Docker; set ESDM2PYTHON_TEST_STACK=<free port> (it uses that port and the next), and
ESDM2PYTHON_TEST_STACK_PREFIX to name its compose projects.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from esdm2python.adapters.django import DjangoEventSourcingAdapter
from esdm2python.adapters.django import DjangoEventSourcingDbAdapter
from esdm2python.model import create_model, load_directory
from esdm2python.runtime import query

ROOT = Path(__file__).resolve().parents[1]
PORT = os.environ.get("ESDM2PYTHON_TEST_STACK")
PREFIX = os.environ.get("ESDM2PYTHON_TEST_STACK_PREFIX", "esdm2python-stack")  # compose project names
pytestmark = pytest.mark.skipif(not PORT, reason="ESDM2PYTHON_TEST_STACK not set")

NAMES = ["Müller Metallbau", "Mueller & Söhne", "Zerspanung Kunz", "Fräserei Groß", "Grosse Fräsen", "Gießerei Weiß",
         "Straßenbau 2", "Ver-Zinkerei", "Holz 10 KG", "Präzisionsteile"]
TITLES = [["Metallbearbeitung"], ["Zerspanung", "Drehen"], ["Fräsen"], ["Gießen"], []]
QUERIES = ["muller", "mueller", "mül", "fraesen", "fräserei", "gross", "groß", "zerspanung", "zersp", "weiss",
           "strasse", "verzinken", "metalbau", "2", "okapi", "zebra", "präzision", "olda"]


def _http(port: int, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}/{path}", data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        text = error.read().decode()
        try:
            return error.code, json.loads(text)
        except ValueError:
            return error.code, text
    except (urllib.error.URLError, ConnectionError):
        return None, None


def _boot(adapter, slug: str, port: int, tmp_path: Path) -> tuple[Path, str]:
    import yaml

    model = create_model(load_directory(ROOT / "examples/search/model"))
    adapter().generate(model, {}).write_to(tmp_path / "app")
    stack = next(p.parent for p in sorted((tmp_path / "app").glob("**/compose.yaml")))
    doc = yaml.safe_load((stack / "compose.yaml").read_text())
    for name, service in doc["services"].items():
        service.pop("ports", None)
        if name == "api":
            service["ports"] = [f"127.0.0.1:{port}:8000"]
    (stack / "compose.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    project = f"{PREFIX}-{slug}-{port}"
    subprocess.run(["docker", "compose", "-p", project, "up", "-d", "--build", "--quiet-pull"], cwd=stack,
                   check=True, capture_output=True, timeout=900)
    deadline = time.time() + 240
    while time.time() < deadline and _http(port, "GET", "_dev/catalog")[0] != 200:
        time.sleep(2)
    return stack, project


def _expected(spec_name: str, rows: list[dict], params: dict, specs: dict) -> dict:
    return query.run(specs[spec_name], rows, params)[1]


def _scenario(port: int, specs: dict) -> list:
    companies = {}
    for i in range(40):
        row = {"slug": f"s{i}", "name": f"{NAMES[i % len(NAMES)]} {i % 3}", "city": ["Olda", "Siegal"][i % 2],
               "district": ["Olda", "Siegal"][i % 2], "branchCodes": [["25"], ["28"]][i % 2],
               "branchTitles": TITLES[i % len(TITLES)], "description": "Präzision aus Südwestheide",
               "lat": 51.0 + i / 1000, "lng": -12.0, "listedOn": f"2021-01-{10 + i % 9}"}
        status, body = _http(port, "POST", "listing/list-company", row)
        assert status == 200, body
        companies[body["id"]] = {"id": body["id"], **row}
    renamed = list(companies)[:12]
    for n, company in enumerate(renamed):
        name = ["Okapiwerk", "Zebra Fräsen", "Müllerei"][n % 3] + f" {n}"
        assert _http(port, "POST", "listing/rename-company", {"id": company, "name": name})[0] == 200
        companies[company]["name"] = name
    plain = list(companies.values())
    tuned = [{k: r[k] for k in ("id", "name", "city", "branchTitles", "description")} for r in plain]
    wanted = {"listing/find-companies": ("SPEC_FIND_COMPANIES", plain),
              "listing/find-companies-tuned": ("SPEC_FIND_COMPANIES_TUNED", tuned)}
    # the projection runs behind the commands: wait until every row is there with its last name
    deadline = time.time() + 120
    while time.time() < deadline:
        body = _http(port, "GET", "listing/find-companies?sort=name&pageSize=50")[1]
        if isinstance(body, dict) and body.get("items") == _expected("SPEC_FIND_COMPANIES", plain, {"sort": ["name"], "pageSize": ["50"]}, specs)["items"]:
            break
        time.sleep(1)
    differing = []
    for path, (spec_name, rows) in wanted.items():
        for q in QUERIES:
            for extra in ({}, {"sort": ["name"]}, {"page": ["2"], "pageSize": ["3"]}):
                params = {"q": [q], **extra}
                got = _http(port, "GET", f"{path}?{urllib.parse.urlencode(params, doseq=True)}")[1]
                if got != _expected(spec_name, rows, params, specs):
                    differing.append((path, params))
    return differing


# kills one of the worker's extra processes the way a crash would; its parent then ends the container
KILL_PART = ("import os, signal\n"
             "for pid in filter(str.isdigit, os.listdir('/proc')):\n"
             "    if b'--part=1' in open(f'/proc/{pid}/cmdline', 'rb').read():\n"
             "        os.kill(int(pid), signal.SIGKILL)\n")


def _compose(stack: Path, project: str, *args: str) -> str:
    return subprocess.run(["docker", "compose", "-p", project, *args], cwd=stack, capture_output=True,
                          text=True, timeout=300).stdout


def _a_crashed_worker_comes_back(port: int, stack: Path, project: str) -> None:
    # catches a worker service without a restart policy: one crash and nothing is projected again
    container = _compose(stack, project, "ps", "-q", "worker").strip()
    _compose(stack, project, "exec", "-T", "worker", "python", "-c", KILL_PART)
    deadline = time.time() + 120
    while time.time() < deadline:
        state = subprocess.run(["docker", "inspect", "-f", "{{.RestartCount}} {{.State.Running}}", container],
                               capture_output=True, text=True).stdout.split()
        if state and int(state[0]) >= 1 and state[1] == "true":
            break
        time.sleep(1)
    else:
        raise AssertionError(f"the worker did not come back after a crash: {state}")
    status, body = _http(port, "POST", "listing/list-company", {"slug": "late", "name": "Nachzügler Werk"})
    assert status == 200, body
    deadline = time.time() + 120
    while time.time() < deadline:
        found = _http(port, "GET", "listing/find-companies?" + urllib.parse.urlencode({"q": "nachzügler"}))[1]
        if isinstance(found, dict) and found.get("total") == 1:
            break
        time.sleep(1)
    else:
        raise AssertionError("the restarted worker projects nothing")
    health = _http(port, "GET", "health")[1]
    assert health["status"]["subscriptions"] == "OK" and not health["haltedSubscriptions"], health


def _specs(stack: Path) -> dict:
    scope: dict = {}
    source = (stack / "listing/finders.py").read_text()
    for name in ("SPEC_FIND_COMPANIES", "SPEC_FIND_COMPANIES_TUNED"):
        start = source.index(f"{name} = ")
        end = source.index("\n\n\n", start)
        exec(compile(source[start:end], "finders", "exec"), scope)
    return scope


@pytest.mark.parametrize("adapter,slug,offset", [(DjangoEventSourcingAdapter, "pg", 0), (DjangoEventSourcingDbAdapter, "esdb", 1)])
def test_the_running_stack_projects_and_searches_like_the_runtime(adapter, slug, offset, tmp_path):
    pytest.importorskip("yaml")
    port = int(PORT) + offset
    stack, project = _boot(adapter, slug, port, tmp_path)
    try:
        assert _http(port, "GET", "_dev/catalog")[0] == 200, "the api never became ready"
        differing = _scenario(port, _specs(stack))
        assert not differing, differing[:5]
        down = subprocess.run(["docker", "compose", "-p", project, "ps", "-a", "--format", "{{.Service}} {{.State}} {{.ExitCode}}"],
                              cwd=stack, capture_output=True, text=True)
        dead = [line for line in down.stdout.splitlines() if " exited " in line and not line.endswith(" 0")]
        assert not dead, dead
        _a_crashed_worker_comes_back(port, stack, project)
    finally:
        subprocess.run(["docker", "compose", "-p", project, "down", "-v", "--remove-orphans", "--rmi", "local"],
                       cwd=stack, capture_output=True, timeout=300)
