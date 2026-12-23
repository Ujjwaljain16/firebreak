from datetime import UTC, datetime
from typing import Any

from firebreak.domain.records import Evidence
from firebreak.harness import postmortem
from firebreak.harness.run_events import Event

AT = datetime(2026, 12, 23, 14, 5, tzinfo=UTC)
ALERT = {"commonLabels": {"alertname": "CheckoutErrors", "service": "checkout"}}


def _event(seq: int, kind: str, **payload: Any) -> Event:
    return Event(seq=seq, kind=kind, node=None, task=None, payload=payload, at=AT)


def _evidence(id_: str, tool: str) -> Evidence:
    return Evidence(
        id=id_, at=AT, tool=tool, args={"service": "checkout"}, fingerprint=id_, latency_ms=3,
        tokens=10, summary={},
    )  # fmt: skip


EVENTS = [
    _event(1, "run.started", attempt=1),
    _event(2, "node.finished"),
    _event(
        3,
        "remediation.proposed",
        action_type="rollback_deploy",
        target_service="checkout",
        params={"to_version": "1.4.0"},
    ),
    _event(4, "policy.decided", verdict="approval_required", reasons=["production asks first"]),
    _event(5, "approval.requested", expires_at="2026-12-23T15:05:00+00:00"),
    _event(6, "approval.decided", decision="approved", by="sam", reason=""),
    _event(7, "action.executing", to_version="1.4.0"),
    _event(8, "recovery.checked", recovered=True),
    _event(9, "run.finished", status="completed"),
]
EVIDENCE = [_evidence("ev-1a2b", "list_deploys"), _evidence("ev-3c4d", "query_metrics")]
DIAGNOSIS = {
    "hypotheses": [
        {
            "service": "checkout",
            "fault_class": "deploy_regression",
            "confidence": 0.82,
            "summary": "errors began a minute after checkout 1.5.0 shipped",
            "evidence_ids": ["ev-1a2b", "ev-3c4d", "ev-gone"],
        },
        {"service": "payment", "fault_class": "dependency_latency", "confidence": 0.1},
    ]
}


def test_the_draft_tells_the_run_and_cites_every_claim() -> None:
    text = postmortem.draft("run-1", ALERT, DIAGNOSIS, EVENTS, EVIDENCE)
    assert text.startswith("# Postmortem draft: CheckoutErrors")
    assert postmortem.uncited(text, EVENTS, EVIDENCE) == []
    assert (
        "- 14:05:00 UTC: A fix was proposed: rollback_deploy on checkout (to_version 1.4.0). [e3]"
        in text
    )
    assert "sam approved the fix. [e6]" in text
    assert "The alert stopped firing. [e8]" in text
    likeliest = next(line for line in text.splitlines() if "likeliest" in line)
    assert likeliest.endswith("[e9][ev-1a2b][ev-3c4d]")  # ev-gone isn't in the record
    assert "node.finished" not in text
    assert "## Impact\n\n_For the team to write._" in text


def test_the_checker_rejects_an_uncited_claim_and_a_made_up_citation() -> None:
    text = postmortem.draft("run-1", ALERT, DIAGNOSIS, EVENTS, EVIDENCE)
    edited = text.replace(
        "## Impact",
        "- The outage cost about 2,000 orders.\n"
        "- Checkout was patched at 14:30. [e42]\n\n## Impact",
    )
    assert postmortem.uncited(edited, EVENTS, EVIDENCE) == [
        "- The outage cost about 2,000 orders.",
        "- Checkout was patched at 14:30. [e42]",
    ]


def test_a_run_without_a_diagnosis_or_evidence_leaves_those_to_people() -> None:
    events = [_event(1, "run.started", attempt=1), _event(2, "run.finished", status="failed")]
    text = postmortem.draft("run-2", {}, None, events, [])
    assert "_For the team to write._ The run recorded no diagnosis." in text
    assert "_For the team to write._ The run gathered no evidence." in text
    assert postmortem.uncited(text, events, []) == []
