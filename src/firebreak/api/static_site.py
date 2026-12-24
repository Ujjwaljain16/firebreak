"""A static copy of the dashboard over a few recorded runs, to publish without a server.

It asks a running Firebreak API what the dashboard would ask, for the chosen runs only, and
writes each answer to data/ under the name the dashboard's recorded mode looks up
(`dataName` in ui/api.js). The copy can't change anything: it has no approvals, its viewer may
not decide, and the dashboard refuses every write while it is in recorded mode.
"""

import re
import shutil
from pathlib import Path
from typing import Any

import httpx

UI = Path(__file__).parent / "ui"
RUNS_PAGE = "/v1/runs?limit=60"  # what the dashboard asks for its run list
VIEWER = {"user": "visitor", "role": "viewer", "tenant_id": "default", "may_decide": False}


def data_name(path: str) -> str:
    where, _, query = path.lstrip("/").partition("?")
    return f"data/{where}" + (f"__{re.sub(r'[^A-Za-z0-9]', '_', query)}" if query else "")


def _write(out: Path, name: str, body: str) -> None:
    target = out / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8", newline="\n")


def build(client: httpx.Client, token: str, out: Path, run_ids: list[str]) -> None:
    auth = {"Authorization": f"Bearer {token}"}

    def get(path: str) -> httpx.Response:
        found = client.get(path, headers=auth)
        found.raise_for_status()
        return found

    def save(path: str, body: Any) -> None:
        _write(out, f"{data_name(path)}.json", httpx.Response(200, json=body).text)

    shutil.copytree(UI, out / "ui", dirs_exist_ok=True)
    page = (UI / "index.html").read_text(encoding="utf-8")
    page = page.replace('<html lang="en">', '<html lang="en" data-recorded="1">')
    page = re.sub(r'(href|src)="/ui/', r'\1="ui/', page)
    _write(out, "index.html", page)

    chosen = set(run_ids)
    listed = get(RUNS_PAGE).json()
    save(RUNS_PAGE, {**listed, "runs": [r for r in listed["runs"] if r["id"] in chosen]})
    save("/v1/me", VIEWER)
    save("/v1/approvals?status=pending", {"approvals": []})
    for run_id in run_ids:
        base = f"/v1/runs/{run_id}"
        for part in ("", "/graph", "/evidence", "/memory"):
            save(base + part, get(base + part).json())
        _write(out, f"{data_name(base + '/events')}.sse", get(base + "/events").text)
        _write(out, f"{data_name(base + '/postmortem')}.md", get(base + "/postmortem").text)
    reports = get("/v1/evals/reports").json()
    save("/v1/evals/reports", reports)
    for report in reports["reports"]:
        path = f"/v1/evals/reports/{report['name']}"
        save(path, get(path).json())
