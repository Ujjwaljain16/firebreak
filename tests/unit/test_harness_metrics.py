"""The harness's Prometheus metrics move when what they count happens (report §18.1)."""

from pathlib import Path

import pytest
from prometheus_client.parser import text_string_to_metric_families

from firebreak.harness.budget import Budget, Limits
from firebreak.harness.model_gateway import BudgetExceeded, load_profile
from firebreak.telemetry import metrics
from tests.unit.messages_api import Sink as BudgetSink
from tests.unit.test_model_gateway import ROUTES, USER, Server, _gateway, _message, _text
from tests.unit.test_tool_gateway import Recorder
from tests.unit.test_tool_gateway import _gateway as _tool_gateway


def _value(name: str, **labels: str) -> float:
    return metrics.REGISTRY.get_sample_value(name, labels) or 0.0


async def test_a_model_call_counts_its_tokens_by_role_model_and_kind(tmp_path: Path) -> None:
    server = Server(_message([_text("ok")], input_tokens=120, output_tokens=7))
    gw, _ = _gateway(load_profile(ROUTES, "anthropic"), server, tmp_path)
    model = load_profile(ROUTES, "anthropic").model_for("workhorse")
    tokens = {"role": "lead", "model": model}
    before_in = _value("firebreak_llm_tokens_total", **tokens, kind="input")
    before_out = _value("firebreak_llm_tokens_total", **tokens, kind="output")
    before_calls = _value("firebreak_llm_calls_total", **tokens, outcome="ok")

    await gw.create(tier="workhorse", role="lead", system="s", messages=USER)

    assert _value("firebreak_llm_tokens_total", **tokens, kind="input") - before_in == 120
    assert _value("firebreak_llm_tokens_total", **tokens, kind="output") - before_out == 7
    assert _value("firebreak_llm_calls_total", **tokens, outcome="ok") - before_calls == 1


async def test_a_tool_call_counts_its_outcome_and_latency(tmp_path: Path) -> None:
    gateway, _ = _tool_gateway(tmp_path, Recorder())
    ok = _value("firebreak_tool_calls_total", tool="echo", outcome="ok")
    bad = _value("firebreak_tool_calls_total", tool="echo", outcome="error")
    timed = _value("firebreak_tool_latency_seconds_count", tool="echo")

    await gateway.call("echo", {"text": "hi"})
    await gateway.call("echo", {"text": "hi"})  # a duplicate is still a call
    await gateway.call("echo", {})  # invalid args

    assert _value("firebreak_tool_calls_total", tool="echo", outcome="ok") - ok == 2
    assert _value("firebreak_tool_calls_total", tool="echo", outcome="error") - bad == 1
    assert _value("firebreak_tool_latency_seconds_count", tool="echo") - timed == 3


def test_a_refused_reservation_counts_which_budget_ran_out() -> None:
    budget = Budget(BudgetSink(), Limits(max_calls=1, max_tokens=1_000))
    calls = _value("firebreak_budget_exhausted_total", kind="calls")
    tokens = _value("firebreak_budget_exhausted_total", kind="tokens")
    budget.reserve(500)
    with pytest.raises(BudgetExceeded):
        budget.reserve(10)
    budget.release(500)
    with pytest.raises(BudgetExceeded):
        budget.reserve(2_000)
    assert _value("firebreak_budget_exhausted_total", kind="calls") - calls == 1
    assert _value("firebreak_budget_exhausted_total", kind="tokens") - tokens == 1


def test_the_exposition_parses_and_names_every_metric() -> None:
    names = {f.name for f in text_string_to_metric_families(metrics.render().decode())}
    assert set(metrics.NAMES) <= names


def test_queue_depth_is_counted_when_scraped_not_before() -> None:
    counted: list[int] = []

    def count() -> dict[str, int]:
        counted.append(1)
        return {"queued": 3, "running": 1}

    registry = metrics.queue_registry(count)
    assert counted == []
    assert registry.get_sample_value("firebreak_queue_depth", {"status": "queued"}) == 3
    assert registry.get_sample_value("firebreak_queue_depth", {"status": "running"}) == 1
    assert registry.get_sample_value("firebreak_queue_depth", {"status": "failed"}) == 0
