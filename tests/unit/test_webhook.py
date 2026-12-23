import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from firebreak.api import cli
from firebreak.domain import webhook


def test_signature_is_hmac_over_stamp_dot_body() -> None:
    expected = hmac.new(b"s3cret", b"1700000000.{}", hashlib.sha256).hexdigest()
    assert webhook.signature("s3cret", "1700000000", b"{}") == f"sha256={expected}"
    headers = webhook.signed_headers("s3cret", b"{}", now=1700000000.9)
    assert headers["X-Firebreak-Timestamp"] == "1700000000"
    assert headers["X-Firebreak-Signature"] == f"sha256={expected}"


def test_alert_command_posts_a_signed_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    alert = tmp_path / "alert.json"
    alert.write_text(json.dumps({"alerts": []}), encoding="utf-8")
    monkeypatch.setenv("FIREBREAK_WEBHOOK_SECRET", "s3cret")
    sent: dict[str, Any] = {}

    def post(url: str, **kwargs: Any) -> httpx.Response:
        sent.update(url=url, **kwargs)
        return httpx.Response(200, json={"run_id": "r-1", "duplicate": False})

    monkeypatch.setattr(httpx, "post", post)
    assert cli.main(["alert", str(alert), "--agent", "multi-agent"]) == 0
    assert sent["url"] == "http://127.0.0.1:8780/v1/alerts/alertmanager"
    assert sent["params"] == {"agent": "multi-agent"}
    stamp = sent["headers"]["X-Firebreak-Timestamp"]
    assert sent["headers"]["X-Firebreak-Signature"] == webhook.signature(
        "s3cret", stamp, alert.read_bytes()
    )
    assert "queued run r-1" in capsys.readouterr().out
