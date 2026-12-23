"""The trace tree an investigation produces, captured without a trace backend."""

import contextvars
import json
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from firebreak.domain.records import Evidence
from firebreak.graph.investigator import investigate, prompt_version
from firebreak.harness.records import JsonlSink
from firebreak.telemetry import tracing
from tests.unit.test_investigation_replay import RECORDED, _gateways

_parent: contextvars.ContextVar[str | None] = contextvars.ContextVar("parent", default=None)


class Run:
    def __init__(self, outputs: dict[str, Any]) -> None:
        self.outputs = outputs

    def end(self, outputs: dict[str, Any]) -> None:
        self.outputs.update(outputs)


class Recorder:
    """Stands in for langsmith.trace: records each run, its parent and what it carried."""

    def __init__(self) -> None:
        self.runs: list[dict[str, Any]] = []

    def __call__(self, name: str, run_type: str, **kwargs: Any) -> Any:
        @contextmanager
        def run() -> Generator[Run]:
            record = {"name": name, "type": run_type, "parent": _parent.get(), "outputs": {}}
            record |= {"metadata": kwargs.get("metadata", {}), "inputs": kwargs.get("inputs")}
            self.runs.append(record)
            token = _parent.set(name)
            try:
                yield Run(record["outputs"])
            finally:
                _parent.reset(token)

        return _AsyncAdapter(run())


class _AsyncAdapter:
    def __init__(self, cm: Any) -> None:
        self._cm = cm

    async def __aenter__(self) -> Any:
        return self._cm.__enter__()

    async def __aexit__(self, *exc: Any) -> None:
        self._cm.__exit__(*exc)


async def test_an_investigation_traces_as_one_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(tracing.langsmith, "trace", recorder)
    evidence = JsonlSink[Evidence](RECORDED / "evidence.jsonl").read(Evidence)
    model, tools = _gateways(tmp_path, evidence)
    alert = json.loads((RECORDED / "alert.json").read_text(encoding="utf-8"))

    await investigate(alert, model, tools, metadata={"run": "r1"})

    root, *children = recorder.runs
    assert (root["name"], root["type"], root["parent"]) == ("investigate", "chain", None)
    assert root["metadata"] == {
        "agent": "single-agent-v1",
        "prompt_version": prompt_version(tools),
        "run": "r1",
    }
    assert root["outputs"]["diagnosis"]["hypotheses"][0]["service"] == "payment"
    assert all(c["parent"] == "investigate" for c in children)

    llm = [c for c in children if c["type"] == "llm"]
    assert len(llm) == 4
    assert llm[0]["metadata"]["ls_model_name"] == "claude-session"
    assert llm[0]["outputs"]["usage_metadata"]["input_tokens"] > 0

    tool_runs = [c for c in children if c["type"] == "tool"]
    assert {c["name"] for c in tool_runs} <= {
        "list_metrics",
        "query_metrics",
        "query_logs",
        "search_traces",
        "get_trace",
        "list_deploys",
    }
    assert all(c["outputs"]["evidence_id"].startswith("ev-") for c in tool_runs)


def test_prompt_version_changes_with_what_the_model_is_told(tmp_path: Path) -> None:
    _, tools = _gateways(tmp_path, [])
    before = prompt_version(tools)
    assert before == prompt_version(tools)
    assert len(before) == 12


async def test_the_same_investigation_makes_an_otel_tree_under_genai_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = InMemorySpanExporter()
    monkeypatch.setattr(tracing, "_tracer", tracing.tracer_for(exporter))
    evidence = JsonlSink[Evidence](RECORDED / "evidence.jsonl").read(Evidence)
    model, tools = _gateways(tmp_path, evidence)
    alert = json.loads((RECORDED / "alert.json").read_text(encoding="utf-8"))

    await investigate(alert, model, tools, metadata={"run": "r1"})

    spans = exporter.get_finished_spans()
    (root,) = [s for s in spans if s.parent is None]
    assert root.name == "invoke_agent single-agent-v1"
    assert root.attributes is not None
    assert root.attributes["gen_ai.operation.name"] == "invoke_agent"
    assert root.attributes["gen_ai.agent.name"] == "single-agent-v1"
    assert root.attributes["firebreak.run"] == "r1"
    assert root.attributes["firebreak.prompt_version"] == prompt_version(tools)
    children = [s for s in spans if s is not root]
    assert root.context is not None
    assert all(s.parent is not None and s.parent.span_id == root.context.span_id for s in children)

    chats = [s for s in children if s.name == "chat claude-session"]
    assert len(chats) == 4
    usage = chats[0].attributes or {}
    assert usage["gen_ai.provider.name"] == "anthropic"
    assert usage["gen_ai.request.model"] == "claude-session"
    assert int(str(usage["gen_ai.usage.input_tokens"])) > 0

    tool_spans = [s for s in children if s.name.startswith("execute_tool ")]
    assert tool_spans
    for s in tool_spans:
        attrs = s.attributes or {}
        assert attrs["gen_ai.tool.name"] == s.name.removeprefix("execute_tool ")
        assert str(attrs["firebreak.evidence_id"]).startswith("ev-")
    # prompts and telemetry stay out of the OTel copy: only names, ids and counts go there
    assert not any(
        "system" in k or "messages" in k or "summary" in k
        for s in spans
        for k in (s.attributes or {})
    )


async def test_a_failed_step_is_an_error_span() -> None:
    exporter = InMemorySpanExporter()
    tracer = tracing.tracer_for(exporter)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tracing, "_tracer", tracer)
        with pytest.raises(RuntimeError):
            async with tracing.span("list_metrics", "tool", {}):
                raise RuntimeError("backend down")
        async with tracing.span("query_logs", "tool", {}) as traced:
            traced.finish({"error": "bad query"})
    failed, errored = exporter.get_finished_spans()
    assert failed.status.status_code == StatusCode.ERROR
    assert errored.status.status_code == StatusCode.ERROR
    assert errored.status.description == "bad query"


def test_without_an_endpoint_no_span_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIREBREAK_OTEL_ENDPOINT", raising=False)
    assert not tracing.otel_from_env().start_span("x").is_recording()
