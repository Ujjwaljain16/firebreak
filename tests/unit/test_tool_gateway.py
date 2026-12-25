import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, Field

from firebreak.domain.records import Evidence
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import ToolGateway, side_by_side
from firebreak.tools.specs import READ_TOOLS, ToolContext, ToolSpec
from firebreak.tools.telemetry import Loki, Prometheus, Tempo, Window

WINDOW = Window(1000, 2000)


class EchoArgs(BaseModel, extra="forbid"):
    text: str = Field(min_length=1, max_length=20)


class Recorder:
    """Stands in for the telemetry clients: counts what actually reached them."""

    def __init__(self, delay_s: float = 0.0, payload: dict[str, Any] | None = None) -> None:
        self.calls: list[str] = []
        self.delay_s = delay_s
        self.payload = payload

    async def run(self, ctx: ToolContext, args: BaseModel) -> dict[str, Any]:
        assert isinstance(args, EchoArgs)
        self.calls.append(args.text)
        await asyncio.sleep(self.delay_s)
        return self.payload or {"echo": args.text}


def _gateway(tmp_path: Path, recorder: Recorder, *, cap: int = 200, timeout_s: float = 1.0):
    spec = ToolSpec("echo", "Echo text back.", EchoArgs, recorder.run, token_cap=cap)
    sink: JsonlSink[Evidence] = JsonlSink(tmp_path / "evidence.jsonl")
    ctx = ToolContext(None, None, None, WINDOW, pivot=1500)  # type: ignore[arg-type]
    return ToolGateway([spec], ctx, sink, timeout_s=timeout_s), sink


@pytest.mark.parametrize(
    "args",
    [{}, {"text": ""}, {"text": "x" * 21}, {"text": 3}, {"text": "ok", "extra": 1}],
)
async def test_invalid_args_never_reach_the_client(tmp_path: Path, args: dict[str, Any]) -> None:
    recorder = Recorder()
    gateway, sink = _gateway(tmp_path, recorder)
    result = await gateway.call("echo", args)
    assert result.error is not None
    assert result.evidence is None
    assert recorder.calls == []
    assert not sink.path.exists()


async def test_unknown_tool_is_an_error_not_an_exception(tmp_path: Path) -> None:
    gateway, _ = _gateway(tmp_path, Recorder())
    result = await gateway.call("drop_tables", {})
    assert result.error == "unknown tool 'drop_tables'; available: echo"


async def test_a_call_writes_citable_evidence(tmp_path: Path) -> None:
    gateway, sink = _gateway(tmp_path, Recorder())
    result = await gateway.call("echo", {"text": "hi"})
    assert result.error is None
    evidence = result.evidence
    assert evidence is not None
    assert evidence.id.startswith("ev-")
    assert (evidence.tool, evidence.args, evidence.summary) == (
        "echo",
        {"text": "hi"},
        {"echo": "hi"},
    )
    assert sink.read(Evidence) == [evidence]
    assert gateway.has_evidence(evidence.id)
    assert not gateway.has_evidence("ev-00000000")


async def test_duplicate_calls_return_the_prior_evidence(tmp_path: Path) -> None:
    recorder = Recorder()
    gateway, sink = _gateway(tmp_path, recorder)
    first = await gateway.call("echo", {"text": "hi"})
    again = await gateway.call("echo", {"text": "hi"})
    assert again.evidence == first.evidence
    assert again.duplicate
    assert recorder.calls == ["hi"]
    assert len(sink.read(Evidence)) == 1


async def test_evidence_ids_are_stable_across_runs(tmp_path: Path) -> None:
    # Replayed model cassettes include evidence ids in their prompts, so ids must not drift
    a, _ = _gateway(tmp_path / "a", Recorder())
    b, _ = _gateway(tmp_path / "b", Recorder())
    first = (await a.call("echo", {"text": "hi"})).evidence
    second = (await b.call("echo", {"text": "hi"})).evidence
    assert first is not None
    assert second is not None
    assert first.id == second.id


async def test_slow_tools_time_out_and_leave_no_evidence(tmp_path: Path) -> None:
    gateway, sink = _gateway(tmp_path, Recorder(delay_s=1.0), timeout_s=0.05)
    result = await gateway.call("echo", {"text": "hi"})
    assert result.error == "echo timed out after 0.05 s"
    assert not sink.path.exists()


async def test_oversized_results_are_refused(tmp_path: Path) -> None:
    gateway, sink = _gateway(tmp_path, Recorder(payload={"rows": ["x" * 100] * 50}), cap=100)
    result = await gateway.call("echo", {"text": "hi"})
    assert result.error is not None
    assert "narrow the query" in result.error
    assert not sink.path.exists()


def test_tool_params_are_what_the_model_sees() -> None:
    sink: JsonlSink[Evidence] = JsonlSink(Path("unused.jsonl"))
    ctx = ToolContext(None, None, None, WINDOW, pivot=1500)  # type: ignore[arg-type]
    params = ToolGateway(READ_TOOLS, ctx, sink).tool_params()
    assert [p["name"] for p in params] == [
        "list_metrics",
        "query_metrics",
        "query_logs",
        "search_traces",
        "get_trace",
        "list_deploys",
    ]
    for p in params:
        assert p["description"]
        assert p["input_schema"]["type"] == "object"
        assert p["input_schema"]["additionalProperties"] is False


# The real read tools, against mock backends ----------------------------------------------------


def _ctx(handler: Any) -> ToolContext:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ToolContext(
        Prometheus(client, "http://p"),
        Loki(client, "http://l"),
        Tempo(client, "http://t"),
        WINDOW,
        1500,
    )


async def test_log_tool_queries_baseline_and_incident_separately(tmp_path: Path) -> None:
    seen: list[tuple[int, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        start, end = int(request.url.params["start"]), int(request.url.params["end"])
        seen.append((start // 10**9, end // 10**9))
        line = "order failed" if start // 10**9 >= 1500 else "order placed"
        stream = {"stream": {"service_name": "checkout"}, "values": [[str(start + 1), line]]}
        return httpx.Response(200, json={"data": {"result": [stream]}})

    sink: JsonlSink[Evidence] = JsonlSink(tmp_path / "evidence.jsonl")
    gateway = ToolGateway(READ_TOOLS, _ctx(handler), sink)
    result = await gateway.call("query_logs", {"logql": '{service_name="checkout"}'})
    assert result.evidence is not None
    assert sorted(seen) == [(1000, 1500), (1500, 2000)]
    flags = {t["template"]: t["new_after_pivot"] for t in result.evidence.summary["templates"]}
    assert flags == {"order failed": True, "order placed": False}


async def test_queries_cannot_leave_the_incident_window(tmp_path: Path) -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json={"data": {"result": []}})

    sink: JsonlSink[Evidence] = JsonlSink(tmp_path / "evidence.jsonl")
    gateway = ToolGateway(READ_TOOLS, _ctx(handler), sink)
    result = await gateway.call("query_metrics", {"promql": "up", "start": 0, "end": 99999})
    assert result.error is not None  # the window is not the model's to choose
    await gateway.call("query_metrics", {"promql": "up"})
    (url,) = seen
    # Inside the window, on the step's grid (15 s by default)
    assert (float(url.params["start"]), float(url.params["end"])) == (1005, 1995)


async def test_list_metrics_hides_pipeline_series_and_filters(tmp_path: Path) -> None:
    names = [
        "otelcol_exporter_sent",
        "up",
        "scrape_duration_seconds",
        "payment_charged_cents_total",
        "checkout_order_amount_cents_total",
        "http_server_request_duration_seconds_count",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/api/v1/label/__name__/values")
        assert float(request.url.params["start"]) == WINDOW.start  # pinned to the incident
        return httpx.Response(200, json={"data": names})

    sink: JsonlSink[Evidence] = JsonlSink(tmp_path / "evidence.jsonl")
    gateway = ToolGateway(READ_TOOLS, _ctx(handler), sink)
    everything = await gateway.call("list_metrics", {})
    assert everything.evidence is not None
    assert everything.evidence.summary["metrics"] == [
        "checkout_order_amount_cents_total",
        "http_server_request_duration_seconds_count",
        "payment_charged_cents_total",
    ]
    cents = await gateway.call("list_metrics", {"contains": "cents"})
    assert cents.evidence is not None
    assert len(cents.evidence.summary["metrics"]) == 2


async def test_it_remembers_which_backends_are_still_down(tmp_path: Path) -> None:
    status = {"code": 503}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status["code"], json={"data": {"result": []}})

    async def no_wait(_: float) -> None: ...

    sink: JsonlSink[Evidence] = JsonlSink(tmp_path / "evidence.jsonl")
    gateway = ToolGateway(READ_TOOLS, _ctx(handler), sink, sleep=no_wait)
    assert gateway.unavailable() == ()
    failed = await gateway.call("query_metrics", {"promql": "up"})
    assert failed.kind == "unavailable"
    assert gateway.unavailable() == ("prometheus",)
    status["code"] = 400  # a bad query says nothing about whether the backend is up
    await gateway.call("query_logs", {"logql": "{"})
    assert gateway.unavailable() == ("prometheus",)
    status["code"] = 200  # back: it no longer counts as down
    await gateway.call("query_metrics", {"promql": "up"})
    assert gateway.unavailable() == ()


async def test_the_same_call_made_twice_at_once_is_one_query_and_a_repeat(tmp_path: Path) -> None:
    recorder = Recorder(delay_s=0.02)
    gateway, sink = _gateway(tmp_path, recorder)
    first, second = await side_by_side([gateway.call("echo", {"text": "hi"}) for _ in range(2)])
    assert recorder.calls == ["hi"]
    assert [first.duplicate, second.duplicate] == [False, True]
    assert first.evidence == second.evidence
    assert len(sink.read(Evidence)) == 1


async def test_side_by_side_stops_the_rest_when_one_raises() -> None:
    stopped: list[str] = []

    async def slow() -> None:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            stopped.append("slow")
            raise

    async def broken() -> None:
        await asyncio.sleep(0)
        raise LookupError("broken")

    with pytest.raises(LookupError):
        await side_by_side([slow(), broken()])
    await asyncio.sleep(0)
    assert stopped == ["slow"]


async def test_evidence_is_written_in_the_order_asked_whichever_answers_first(
    tmp_path: Path,
) -> None:
    """The slowest is asked first, one fails at once, and the last repeats the first."""
    waits = {"slow": 0.06, "mid": 0.03, "quick": 0.0}
    asked: list[str] = []

    async def run(ctx: ToolContext, args: BaseModel) -> dict[str, Any]:
        assert isinstance(args, EchoArgs)
        asked.append(args.text)
        await asyncio.sleep(waits[args.text])
        return {"echo": args.text}

    spec = ToolSpec("echo", "Echo text back.", EchoArgs, run, token_cap=200)
    sink: JsonlSink[Evidence] = JsonlSink(tmp_path / "evidence.jsonl")
    ctx = ToolContext(None, None, None, WINDOW, pivot=1500)  # type: ignore[arg-type]
    gateway = ToolGateway([spec], ctx, sink)
    texts = ["slow", "", "mid", "quick", "slow"]
    results = await gateway.call_all([("echo", {"text": text}) for text in texts])

    written = [e.args["text"] for e in sink.read(Evidence)]
    assert written == ["slow", "mid", "quick"]
    assert sorted(asked) == ["mid", "quick", "slow"]
    assert [r.kind for r in results] == [None, "invalid_args", None, None, None]
    assert [r.duplicate for r in results] == [False, False, False, False, True]


async def test_two_agents_asking_the_same_things_in_opposite_order_both_finish(
    tmp_path: Path,
) -> None:
    recorder = Recorder(delay_s=0.01)
    gateway, sink = _gateway(tmp_path, recorder)
    there = [("echo", {"text": "a"}), ("echo", {"text": "b"})]
    async with asyncio.timeout(2):
        await asyncio.gather(gateway.call_all(there), gateway.call_all(there[::-1]))
    assert sorted(recorder.calls) == ["a", "b"]
    assert len(sink.read(Evidence)) == 2
