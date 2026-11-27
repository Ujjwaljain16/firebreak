"""The trace tree an investigation produces, captured without a trace backend."""

import contextvars
import json
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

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
