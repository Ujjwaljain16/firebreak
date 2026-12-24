import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from firebreak.api import static_site

UI = Path(__file__).resolve().parents[2] / "src" / "firebreak" / "api" / "ui"
CASES = [
    ("/v1/me", "data/v1/me"),
    ("/v1/runs?limit=60", "data/v1/runs__limit_60"),
    ("/v1/approvals?status=pending", "data/v1/approvals__status_pending"),
    ("/v1/runs/run-1/graph", "data/v1/runs/run-1/graph"),
    ("/v1/evals/reports/a-b.md", "data/v1/evals/reports/a-b.md"),
]


@pytest.mark.parametrize(("path", "name"), CASES)
def test_responses_are_named_as_the_dashboard_looks_them_up(path: str, name: str) -> None:
    assert static_site.data_name(path) == name


def test_the_dashboard_names_them_the_same_way() -> None:
    # The JS twin of data_name, checked against the same table by reading its rule
    js = (UI / "api.js").read_text(encoding="utf-8")
    assert 'replace(/^\\//, "")' in js
    assert 'query.replace(/[^A-Za-z0-9]/g, "_")' in js
    assert "`data/${where}${query ? `__${" in js


RUN = {
    "id": "run-1",
    "status": "completed",
    "alertname": "GatewayCheckoutSlow",
    "service": "gateway",
    "agent": "multi-agent",
    "created_at": "2026-12-23T10:00:00+00:00",
}


class Api:
    def __init__(self) -> None:
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode()
        self.asked.append(path)
        assert request.headers["authorization"] == "Bearer tok"
        if path.startswith("/v1/runs?"):
            other = {**RUN, "id": "run-2"}
            return httpx.Response(200, json={"runs": [RUN, other]})
        if path == "/v1/runs/run-1/events":
            return httpx.Response(200, text="id: 1\nevent: run.started\ndata: {}\n\n")
        if path == "/v1/runs/run-1/postmortem":
            return httpx.Response(200, text="# Postmortem\n")
        if path == "/v1/evals/reports":
            return httpx.Response(200, json={"reports": [{"name": "r.md"}]})
        if path == "/v1/evals/reports/r.md":
            return httpx.Response(200, json={"name": "r.md", "markdown": "# r"})
        return httpx.Response(200, json={"path": path})


def _read(out: Path, name: str) -> Any:
    return json.loads((out / f"{name}.json").read_text(encoding="utf-8"))


def test_the_site_holds_the_dashboard_and_only_the_chosen_runs(tmp_path: Path) -> None:
    api = Api()
    client = httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(api))
    out = tmp_path / "site"
    static_site.build(client, "tok", out, ["run-1"])

    page = (out / "index.html").read_text(encoding="utf-8")
    assert 'data-recorded="1"' in page
    assert not re.search(r'(href|src)="/', page)  # relative, so it works under any path
    assert (out / "ui" / "app.js").exists()

    assert [r["id"] for r in _read(out, "data/v1/runs__limit_60")["runs"]] == ["run-1"]
    assert _read(out, "data/v1/approvals__status_pending") == {"approvals": []}
    assert _read(out, "data/v1/me")["may_decide"] is False
    for part in ("", "/graph", "/evidence", "/memory"):
        assert _read(out, f"data/v1/runs/run-1{part}")["path"] == f"/v1/runs/run-1{part}"
    sse = (out / "data/v1/runs/run-1/events.sse").read_text(encoding="utf-8")
    assert "event: run.started" in sse
    assert _read(out, "data/v1/evals/reports/r.md")["markdown"] == "# r"
    assert not any("run-2" in p for p in api.asked)
