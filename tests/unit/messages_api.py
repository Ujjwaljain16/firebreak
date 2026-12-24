"""A scripted stand-in for the Messages API, for tests that run the real model gateway offline.

Each scripted turn is either a response body or a function of the request body, so a fake model
can react to what it was sent (for example, cite the evidence id a tool returned).
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anthropic
import httpx2

from firebreak.domain.records import LlmCall
from firebreak.harness.model_gateway import (
    CallSink,
    Cassettes,
    ModelGateway,
    Prices,
    load_profile,
)

ROOT = Path(__file__).resolve().parents[2]

type Turn = dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]


def message(content: list[dict[str, Any]], stop: str = "end_turn") -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "m",
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 100, "output_tokens": 20},
    }


def text(body: str) -> dict[str, Any]:
    return {"type": "text", "text": body}


def tool_use(name: str, payload: dict[str, Any], id_: str = "toolu_1") -> dict[str, Any]:
    return {"type": "tool_use", "id": id_, "name": name, "input": payload}


def calls(*uses: dict[str, Any]) -> dict[str, Any]:
    return message(list(uses), stop="tool_use")


def tool_results(body: dict[str, Any]) -> list[dict[str, Any]]:
    """The tool_result blocks in the last user message of a request."""
    content = body["messages"][-1]["content"]
    return [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]


def _unmarked(content: str) -> str:
    # A tool result marked as untrusted data still carries the same JSON inside
    from firebreak.graph.spotlight import CLOSE, OPEN

    return content.removeprefix(OPEN).removesuffix(CLOSE).strip()


def evidence_ids(body: dict[str, Any]) -> list[str]:
    """Every evidence id the model has been given so far, in order."""
    return [
        json.loads(_unmarked(block["content"]))["evidence_id"]
        for m in body["messages"]
        if m["role"] == "user" and isinstance(m["content"], list)
        for block in m["content"]
        if block.get("type") == "tool_result" and not block.get("is_error")
    ]


class Server:
    def __init__(self, *turns: Turn) -> None:
        self.turns = list(turns)
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        turn = self.turns.pop(0)
        return httpx2.Response(200, json=turn(body) if callable(turn) else turn)


class Sink:
    def __init__(self) -> None:
        self.calls: list[LlmCall] = []

    def append(self, record: LlmCall) -> None:
        self.calls.append(record)


def gateway(
    server: Callable[[httpx2.Request], httpx2.Response],
    tmp_path: Path,
    profile: str = "companion-session",
    sink: CallSink | None = None,
) -> ModelGateway:
    client = anthropic.AsyncAnthropic(
        api_key="test",
        base_url="http://gateway.test",
        max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(server)),
    )
    return ModelGateway(
        load_profile(ROOT / "config" / "model_routes.toml", profile),
        sink or Sink(),
        Cassettes(tmp_path / "cassettes", "live"),
        Prices.load(ROOT / "config" / "prices.toml"),
        client=client,
    )
