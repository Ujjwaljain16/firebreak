"""The eval suite's --via-api agent: alerts go through the webhook, diagnoses come back."""

import hashlib
import hmac
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from firebreak.domain.diagnosis import Diagnosis
from firebreak.evals.agents import via_api
from firebreak.graph.investigator import InvestigationError

ALERT = {"groupKey": "g", "alerts": [{"labels": {"alertname": "A"}}]}
DIAGNOSIS = {"agent": "heuristic-v1", "status": "no_fault", "hypotheses": []}


class Api:
    """The webhook plus a run that is queued twice, then ends as scripted."""

    def __init__(self, final: dict[str, Any]) -> None:
        self.final = final
        self.polls = 0
        self.posted: httpx.Request | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            self.posted = request
            return httpx.Response(202, json={"run_id": "run-1", "duplicate": False})
        assert request.headers["authorization"] == "Bearer tok"
        self.polls += 1
        if self.polls < 3:
            return httpx.Response(200, json={"status": "queued"})
        return httpx.Response(200, json=self.final)


def _agent(api: Callable[[httpx.Request], httpx.Response]) -> Any:
    client = httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(api))
    return via_api("heuristic", client, secret="sec", token="tok", poll_s=0)  # noqa: S106


def test_it_posts_the_alert_signed_and_returns_the_runs_diagnosis(tmp_path: Path) -> None:
    api = Api({"status": "completed", "diagnosis": DIAGNOSIS})
    diagnosis = _agent(api)(ALERT, tmp_path)
    assert diagnosis == Diagnosis.model_validate(DIAGNOSIS)
    assert api.posted is not None
    body = api.posted.content
    assert json.loads(body) == ALERT
    stamp = api.posted.headers["x-firebreak-timestamp"]
    expected = hmac.new(b"sec", f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    assert api.posted.headers["x-firebreak-signature"] == f"sha256={expected}"
    assert api.posted.url.params["agent"] == "heuristic"
    assert json.loads((tmp_path / "api_run.json").read_text())["run_id"] == "run-1"


def test_a_run_that_ends_without_a_diagnosis_is_a_miss_with_its_reason(tmp_path: Path) -> None:
    api = Api({"status": "failed", "terminal_reason": "gave up after 3 attempts"})
    with pytest.raises(InvestigationError, match="gave up after 3 attempts"):
        _agent(api)(ALERT, tmp_path)


FIRST = {
    "agent": "single-agent-v1",
    "status": "diagnosed",
    "hypotheses": [
        {
            "service": "checkout",
            "fault_class": "deploy_regression",
            "confidence": 0.8,
            "evidence_ids": ["ev-1"],
        }
    ],
}
SECOND = {
    "agent": "single-agent-v1",
    "status": "diagnosed",
    "hypotheses": [
        {
            "service": "payment",
            "fault_class": "dependency_latency",
            "confidence": 0.8,
            "evidence_ids": ["ev-2"],
        }
    ],
}


class SecondLookApi:
    """run-1 escalates after a fix that didn't help and queues run-2, which then completes."""

    def __init__(self, with_second_look: bool) -> None:
        self.with_second_look = with_second_look
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"run_id": "run-1", "duplicate": False})
        path = request.url.path
        self.asked.append(path)
        if path == "/v1/runs/run-1":
            reason = "the service did not recover after rollback of checkout"
            return httpx.Response(
                200, json={"status": "escalated", "terminal_reason": reason, "diagnosis": FIRST}
            )
        if path == "/v1/runs/run-1/events":
            lines = ['id: 1\nevent: run.started\ndata: {"payload": {}}\n\n']
            if self.with_second_look:
                payload = json.dumps({"payload": {"run_id": "run-2"}})
                lines.append(f"id: 2\nevent: run.reinvestigating\ndata: {payload}\n\n")
            lines.append('id: 3\nevent: run.finished\ndata: {"payload": {}}\n\n')
            return httpx.Response(200, text="".join(lines))
        if path == "/v1/runs/run-2":
            return httpx.Response(200, json={"status": "completed", "diagnosis": SECOND})
        raise AssertionError(path)


def test_a_second_look_is_followed_and_its_answer_is_the_one_scored(tmp_path: Path) -> None:
    api = SecondLookApi(with_second_look=True)
    diagnosis = _agent(api)(ALERT, tmp_path)
    assert diagnosis == Diagnosis.model_validate(SECOND)
    recorded = json.loads((tmp_path / "api_run.json").read_text())
    assert recorded == {"run_id": "run-1", "second_look": "run-2"}
    first = json.loads((tmp_path / "first_diagnosis.json").read_text())
    assert first["hypotheses"][0]["service"] == "checkout"


def test_without_a_second_look_the_first_runs_answer_stands(tmp_path: Path) -> None:
    api = SecondLookApi(with_second_look=False)
    assert _agent(api)(ALERT, tmp_path) == Diagnosis.model_validate(FIRST)
    assert not (tmp_path / "first_diagnosis.json").exists()
    assert "/v1/runs/run-2" not in api.asked
