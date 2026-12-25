"""Redaction of secret shapes in untrusted text, before it reaches a model or evidence (D-107).

Every value below is fake, made up for the test; the `gitleaks:allow` marks say so to the
pre-commit secret scan.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from firebreak.graph.investigator import brief_alert
from firebreak.security.redaction import redact
from firebreak.tools.normalize import summarize_deploys, summarize_logs, summarize_trace
from firebreak.tools.telemetry import DeployEvent, Span

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "telemetry"

JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."  # gitleaks:allow
    "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ."  # gitleaks:allow
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"  # gitleaks:allow
)
# Split so the pre-commit private-key scan doesn't take the fake for a real key
PEM = (
    "-----BEGIN RSA " + "PRIVATE KEY-----\n"  # gitleaks:allow
    "MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun\n"  # gitleaks:allow
    "-----END RSA PRIVATE KEY-----"
)

# (text, the part that must not survive)
SECRETS = [
    ("api_key=abc123def456", "abc123def456"),  # gitleaks:allow
    ("token: s3cr3t-value", "s3cr3t-value"),  # gitleaks:allow
    ("client_secret=Zm9vYmFyYmF6cXV4", "Zm9vYmFyYmF6cXV4"),  # gitleaks:allow
    ("Cookie: session=7f3a9c2e1b", "7f3a9c2e1b"),  # gitleaks:allow
    (f"auth header {JWT} rejected", "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"),
    (f"jwt={JWT}", "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ"),
    ("using AKIAIOSFODNN7EXAMPLE for s3", "AKIAIOSFODNN7EXAMPLE"),  # gitleaks:allow
    ("push with ghp_aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789", "ghp_aBcDeF"),  # gitleaks:allow
    ("github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuv", "github_pat_11"),  # gitleaks:allow
    ("slack xoxb-123456789012-abcdefghijkl", "xoxb-1234"),  # gitleaks:allow
    (f"loaded key {PEM} ok", "MIIEowIBAAKCAQEA"),
    ("db postgres://app:hunter2@db.internal:5432/pay", "hunter2"),  # gitleaks:allow
    ("redis://:p4ssw0rd@cache:6379/0", "p4ssw0rd"),  # gitleaks:allow
    ("charged card 4111 1111 1111 1111 ok", "4111 1111 1111 1111"),
    ("charged card 5500-0000-0000-0004", "5500-0000-0000-0004"),
    ("payload x7Kp2QvL9mZr4TbW8sNc3YdF6hJg1AeU0oXi for user", "x7Kp2QvL9mZr4TbW8sNc3YdF6hJg"),
    ("key sk-ant-api03-abcdefghijklmnopqrstuvwxyz", "sk-ant-api03"),  # gitleaks:allow
    ("mail ops@example.com now", "ops@example.com"),
    ('{"user": "ana", "password": "hunter2hunter2"}', "hunter2hunter2"),  # gitleaks:allow
    ("{'password': 'hunter2hunter2'}", "hunter2hunter2"),  # gitleaks:allow
    (r'body="{\"password\":\"hunter2 hunter2\"}"', "hunter2"),  # gitleaks:allow
    ("DB_PASSWORD=hunter2hunter2", "hunter2hunter2"),  # gitleaks:allow
    ("aws_secret_access_key=hunter2hunter2", "hunter2hunter2"),  # gitleaks:allow
    ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"),  # gitleaks:allow
    ('password="correct horse battery"', "horse battery"),  # gitleaks:allow
    ('password="correct horse cut off', "horse cut off"),  # gitleaks:allow
]

# Evidence that looks a little like a secret and must be left exactly as it is
LOOKALIKES = [
    "trace_id=4bf92f3577b34da6a3ce929d0e0e4736 span 00f067aa0ba902b7",
    "order 3f2b8c1e-9d4a-4f6b-a2c7-5e8d1f0b3a92 placed",
    "image sha256:9b2a4f6c8d0e1a3b5c7d9e1f3a5b7c9d1e3f5a7b9c1d3e5f7a9b1c3d5e7f9a1b",
    "deployed payment v1.4.2 (previous v1.4.1)",
    "GET /api/cart/items?limit=50 200 12ms",
    "processed 1734912000123 events",
    "connection pool exhausted (max=20, in_use=20, waiting=137)",
    "used 512 tokens: 40 cached, max_tokens=4000",
    '{"service": "checkout", "status": "error"}',
    "upstream checkout.default.svc.cluster.local:8080 timed out after 2000ms",
]


@pytest.mark.parametrize(("text", "secret"), SECRETS)
def test_secret_shapes_are_masked(text: str, secret: str) -> None:
    assert secret not in redact(text)


@pytest.mark.parametrize("text", LOOKALIKES)
def test_evidence_that_only_looks_secret_is_kept(text: str) -> None:
    assert redact(text) == text


def test_redaction_is_idempotent() -> None:
    for text, _ in SECRETS:
        once = redact(text)
        assert redact(once) == once


def test_a_card_number_that_fails_luhn_is_not_a_card() -> None:
    assert redact("ref 4111 1111 1111 1112") == "ref 4111 1111 1111 1112"


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name / "telemetry.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.iterdir()))
def test_secrets_seeded_into_captured_logs_never_reach_a_summary(name: str) -> None:
    """Real gym log lines with a secret spliced into each: the summary keeps none of them."""
    logs = _fixture(name)["logs"]
    if not logs:
        pytest.skip("no logs captured")
    seeded = [
        {**line, "line": f"{line['line']} {SECRETS[i % len(SECRETS)][0]}"}
        for i, line in enumerate(logs)
    ]
    summary = json.dumps(summarize_logs(seeded, top_k=50))
    for _, secret in SECRETS:
        assert secret not in summary


def test_span_attributes_and_status_are_redacted() -> None:
    span = Span(
        trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
        span_id="00f067aa0ba902b7",
        parent_id=None,
        service="payment",
        name="POST /charge",
        start=0.0,
        duration_ms=12.0,
        error=True,
        attributes={"url.full": "https://u:hunter2@psp.example/charge"},  # gitleaks:allow
        status_message=f"rejected {JWT}",
    )
    summary = json.dumps(summarize_trace([span]))
    assert "hunter2" not in summary
    assert "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c" not in summary


def test_deploy_fields_are_redacted() -> None:
    event = DeployEvent(
        at=1.0,
        service="payment",
        version="ghp_aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789",
        previous_version="v1",
    )  # gitleaks:allow
    assert "ghp_aBcDeF" not in json.dumps(summarize_deploys([event]))


def test_the_alert_brief_redacts_labels_and_annotations() -> None:
    alert = {
        "status": "firing",
        "alerts": [
            {
                "labels": {"alertname": "HighErrorRate", "service": "payment"},
                "annotations": {
                    "summary": "errors for token=s3cr3t-value at postgres://a:hunter2@db/x"
                },  # gitleaks:allow
                "startsAt": "2026-11-27T10:00:00Z",
            }
        ],
    }
    brief = json.dumps(brief_alert(alert))
    assert "s3cr3t-value" not in brief
    assert "hunter2" not in brief
    assert "HighErrorRate" in brief


def test_an_alert_without_secrets_briefs_exactly_as_before() -> None:
    """Recorded runs replay by request hash, so a clean alert's brief must not change."""
    alert = {
        "status": "firing",
        "alerts": [
            {
                "labels": {"alertname": "HighErrorRate", "service": "payment"},
                "annotations": {"summary": "payment 5xx above 5% for 2m"},
                "startsAt": "2026-11-27T10:00:00Z",
                "generatorURL": "http://prometheus/graph?g0.expr=x",
            }
        ],
    }
    assert brief_alert(alert) == {
        "status": "firing",
        "alerts": [{k: alert["alerts"][0][k] for k in ("labels", "annotations", "startsAt")}],
    }
