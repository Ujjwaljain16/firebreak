from pathlib import Path

import httpx
import pytest

from firebreak.domain.records import Evidence
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.tools.specs import READ_TOOLS, ToolContext, read_tools
from firebreak.tools.telemetry import Backend, Loki, Prometheus, Tempo, Window

WINDOW = Window(1000, 2000)


def test_a_backend_reads_its_address_and_login_from_the_environment() -> None:
    env = {
        "FIREBREAK_PROMETHEUS_URL": "https://prom.example",
        "FIREBREAK_PROMETHEUS_TOKEN": "tok",
        "FIREBREAK_TELEMETRY_TENANT": "team-a",
    }
    prom = Backend.from_env(env, "PROMETHEUS", "http://127.0.0.1:9090")
    assert prom.url == "https://prom.example"
    assert prom.headers == {"Authorization": "Bearer tok", "X-Scope-OrgID": "team-a"}
    assert prom.auth is None

    loki = Backend.from_env(
        {"FIREBREAK_LOKI_USER": "123", "FIREBREAK_LOKI_PASSWORD": "pw"}, "LOKI", "http://l"
    )
    assert (loki.url, loki.auth, dict(loki.headers)) == ("http://l", ("123", "pw"), {})

    with pytest.raises(ValueError, match="not both"):
        Backend.from_env(
            {"FIREBREAK_TEMPO_TOKEN": "t", "FIREBREAK_TEMPO_USER": "u"}, "TEMPO", "http://t"
        )


async def test_every_request_carries_the_backends_login() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": {"result": []}})

    env = {"FIREBREAK_PROMETHEUS_TOKEN": "tok", "FIREBREAK_TELEMETRY_TENANT": "team-a"}
    prom = Backend.from_env(env, "PROMETHEUS", "http://p")
    async with prom.client(httpx.MockTransport(handler)) as client:
        await Prometheus(client, prom.url).range("up", WINDOW)
    assert seen[0].headers["Authorization"] == "Bearer tok"
    assert seen[0].headers["X-Scope-OrgID"] == "team-a"

    seen.clear()
    loki = Backend.from_env(
        {"FIREBREAK_LOKI_USER": "u", "FIREBREAK_LOKI_PASSWORD": "p"}, "LOKI", "http://l"
    )
    async with loki.client(httpx.MockTransport(handler)) as client:
        await Loki(client, loki.url).query('{app="x"}', WINDOW)
    assert seen[0].headers["Authorization"].startswith("Basic ")


def test_the_default_tool_text_is_unchanged_and_a_label_reaches_it() -> None:
    assert read_tools() == READ_TOOLS
    described = {t.name: t.description for t in read_tools("app")}
    assert "sum by (app)" in described["query_metrics"]
    assert "service_name" not in described["query_metrics"]


async def test_summaries_group_by_the_configured_label(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "loki" in request.url.host:
            stream = {"stream": {"app": "checkout"}, "values": [["1600000000000", "order failed"]]}
            return httpx.Response(200, json={"data": {"result": [stream]}})
        series = {"metric": {"app": "checkout"}, "values": [[1000, "1"], [2000, "5"]]}
        return httpx.Response(200, json={"data": {"result": [series]}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ctx = ToolContext(
        Prometheus(client, "http://prom"),
        Loki(client, "http://loki"),
        Tempo(client, "http://tempo"),
        WINDOW,
        1500,
        service_label="app",
    )
    sink: JsonlSink[Evidence] = JsonlSink(tmp_path / "evidence.jsonl")
    gateway = ToolGateway(read_tools("app"), ctx, sink)
    metrics = await gateway.call("query_metrics", {"promql": "x"})
    logs = await gateway.call("query_logs", {"logql": '{a="b"}'})
    assert metrics.evidence is not None
    assert logs.evidence is not None
    assert metrics.evidence.summary["series"][0]["app"] == "checkout"
    assert logs.evidence.summary["templates"][0]["service"] == "checkout"
    await client.aclose()
