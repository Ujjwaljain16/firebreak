"""The eval suite's --via-api agent: alerts go through the webhook, diagnoses come back."""

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from firebreak.domain.diagnosis import Diagnosis
from firebreak.evals.suite import via_api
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


def _agent(api: Api) -> Any:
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
