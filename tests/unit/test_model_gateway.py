import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anthropic
import httpx2
import pytest
from anthropic.types import MessageParam
from pydantic import BaseModel, Field

from firebreak.domain.records import LlmCall, Tier
from firebreak.harness.model_gateway import (
    CassetteMiss,
    Cassettes,
    ModelCallError,
    ModelGateway,
    ModelRefusal,
    Prices,
    Profile,
    StructuredOutputError,
    load_profile,
)

ROOT = Path(__file__).resolve().parents[2]
ROUTES = ROOT / "config" / "model_routes.toml"
PRICES = ROOT / "config" / "prices.toml"


class Sink:
    def __init__(self) -> None:
        self.calls: list[LlmCall] = []

    def append(self, record: LlmCall) -> None:
        self.calls.append(record)


def _message(content: list[dict[str, Any]], stop: str = "end_turn", **usage: int) -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "m",
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }
        | usage,
    }


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _tool_use(name: str, payload: dict[str, Any], id_: str = "toolu_1") -> dict[str, Any]:
    return {"type": "tool_use", "id": id_, "name": name, "input": payload}


class Server:
    """Plays the Messages API: returns queued responses and keeps every request it got."""

    def __init__(self, *responses: httpx2.Response | dict[str, Any]) -> None:
        self.responses = list(responses)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        nxt = self.responses.pop(0)
        return nxt if isinstance(nxt, httpx2.Response) else httpx2.Response(200, json=nxt)

    def body(self, i: int = -1) -> dict[str, Any]:
        return json.loads(self.requests[i].content)


def _gateway(
    profile: Profile,
    server: Callable[[httpx2.Request], httpx2.Response],
    tmp_path: Path,
    mode: str = "live",
) -> tuple[ModelGateway, Sink]:
    client = anthropic.AsyncAnthropic(
        api_key="test",
        base_url="http://gateway.test",
        max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(server)),
    )
    sink = Sink()
    cassettes = Cassettes(tmp_path / "cassettes", mode)  # type: ignore[arg-type]
    return ModelGateway(profile, sink, cassettes, Prices.load(PRICES), client=client), sink


USER: list[MessageParam] = [{"role": "user", "content": "hi"}]


# Profiles --------------------------------------------------------------------------------------


def test_profiles_load_and_env_selects_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIREBREAK_MODEL_PROFILE", raising=False)
    assert load_profile(ROUTES).name == "anthropic"
    monkeypatch.setenv("FIREBREAK_MODEL_PROFILE", "companion-session")
    assert load_profile(ROUTES).name == "companion-session"
    monkeypatch.setenv("FIREBREAK_MODEL_PROFILE", "anthropic")
    anthropic_profile = load_profile(ROUTES)
    assert anthropic_profile.model_for("reasoning") == "claude-opus-5-5"
    assert anthropic_profile.model_for("cheap") == "claude-haiku-5-5"
    assert (anthropic_profile.usage, anthropic_profile.billing) == ("measured", "metered")


def test_unknown_profile_and_missing_tier_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown model profile"):
        load_profile(ROUTES, "nope")
    bad = tmp_path / "routes.toml"
    bad.write_text(
        'default_profile = "p"\n[profiles.p]\nusage = "measured"\nbilling = "metered"\n'
        "max_retries = 0\ntimeout_s = 1\nstrict_tools = false\nrefusal_fallbacks = false\n"
        'tiers = { reasoning = "m" }\n'
    )
    with pytest.raises(ValueError, match="no model for tiers"):
        load_profile(bad)


def test_companion_token_is_read_from_its_file_at_call_time(tmp_path: Path) -> None:
    token = tmp_path / "gateway.token"
    token.write_text("first\n")
    profile = Profile(
        "p", {}, "estimated", "subscription", 0, 1, False, False, api_key_file=str(token)
    )
    assert profile.api_key() == "first"
    token.write_text("rotated")
    assert profile.api_key() == "rotated"


# Calls -----------------------------------------------------------------------------------------


async def test_companion_call_routes_by_tier_and_records_estimated_usage(tmp_path: Path) -> None:
    server = Server(_message([_text("ok")]))
    gw, sink = _gateway(load_profile(ROUTES, "companion-session"), server, tmp_path)

    reply = await gw.create(tier="workhorse", role="investigator", system="s", messages=USER)

    assert reply.content[0].type == "text"
    body = server.body()
    assert body["model"] == "claude-session"
    assert "fallbacks" not in body
    assert server.requests[0].headers["X-Agent-Name"] == "firebreak/investigator"
    (call,) = sink.calls
    assert (call.outcome, call.source, call.usage, call.billing) == (
        "ok",
        "live",
        "estimated",
        "subscription",
    )
    assert call.cost_usd is None  # estimated / subscription usage is never costed


async def test_anthropic_route_uses_fallbacks_strict_tools_and_costs_the_call(
    tmp_path: Path,
) -> None:
    server = Server(_message([_text("ok")], cache_read_input_tokens=1000))
    gw, sink = _gateway(load_profile(ROUTES, "anthropic"), server, tmp_path)
    tool: Any = {"name": "t", "description": "d", "input_schema": {"type": "object"}}

    await gw.create(tier="reasoning", role="lead", system="s", messages=USER, tools=[tool])

    req = server.requests[0]
    body = server.body()
    assert "server-side-fallback-2026-07-01" in req.headers["anthropic-beta"]
    assert body["fallbacks"] == "default"
    assert body["tools"][0]["strict"] is True
    # opus-5-5: 100 in x $4 + 20 out x $20 + 1000 cache reads x $0.20, per million
    assert sink.calls[0].cost_usd == pytest.approx((400 + 400 + 200) / 1_000_000)


@pytest.mark.parametrize("tier", ["reasoning", "cheap"])  # with server-side fallbacks, and without
async def test_the_prompt_is_cached_and_a_conversation_only_when_it_goes_on(
    tmp_path: Path, tier: Tier
) -> None:
    server = Server(_message([_text("ok")]), _message([_text("ok")]))
    gw, sink = _gateway(load_profile(ROUTES, "anthropic"), server, tmp_path)

    await gw.create(tier=tier, role="lead", system="s", messages=USER)
    await gw.create(tier=tier, role="lead", system="s", messages=USER, continues=True)

    marked = [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}]
    assert [server.body(i)["system"] for i in (0, 1)] == [marked, marked]
    assert "cache_control" not in server.body(0)
    assert server.body(1)["cache_control"] == {"type": "ephemeral"}
    # Recordings are found by this hash, and caching doesn't change the answer
    assert sink.calls[0].request_hash == sink.calls[1].request_hash


async def test_the_local_gateway_is_not_asked_to_cache(tmp_path: Path) -> None:
    server = Server(_message([_text("ok")]))
    gw, _ = _gateway(load_profile(ROUTES, "companion-session"), server, tmp_path)
    await gw.create(tier="cheap", role="scribe", system="s", messages=USER, continues=True)
    assert "cache_control" not in server.body()
    assert server.body()["system"] == "s"


async def test_no_fallbacks_for_a_model_without_them(tmp_path: Path) -> None:
    server = Server(_message([_text("ok")]))
    gw, _ = _gateway(load_profile(ROUTES, "anthropic"), server, tmp_path)
    await gw.create(tier="cheap", role="scribe", system="s", messages=USER)
    assert "fallbacks" not in server.body()
    assert "server-side-fallback" not in server.requests[0].headers.get("anthropic-beta", "")


async def test_refusal_raises_with_its_category_and_is_recorded(tmp_path: Path) -> None:
    refused = _message([], stop="refusal") | {
        "stop_details": {"type": "refusal", "category": "cyber", "explanation": "x"}
    }
    gw, sink = _gateway(load_profile(ROUTES, "companion-session"), Server(refused), tmp_path)
    with pytest.raises(ModelRefusal) as info:
        await gw.create(tier="reasoning", role="lead", system="s", messages=USER)
    assert info.value.category == "cyber"
    assert sink.calls[0].outcome == "refusal"


@pytest.mark.parametrize(("status", "retryable"), [(429, True), (503, True), (400, False)])
async def test_http_errors_are_classified_and_recorded(
    tmp_path: Path, status: int, retryable: bool
) -> None:
    error = httpx2.Response(
        status, json={"type": "error", "error": {"type": "x", "message": "boom"}}
    )
    gw, sink = _gateway(load_profile(ROUTES, "companion-session"), Server(error), tmp_path)
    with pytest.raises(ModelCallError) as info:
        await gw.create(tier="reasoning", role="lead", system="s", messages=USER)
    assert info.value.retryable is retryable
    assert sink.calls[0].outcome == "error"


# Cassettes -------------------------------------------------------------------------------------


async def test_recorded_call_replays_without_the_network(tmp_path: Path) -> None:
    profile = load_profile(ROUTES, "companion-session")
    recorder, _ = _gateway(
        profile, Server(_message([_text("recorded answer")])), tmp_path, "record"
    )
    first = await recorder.create(tier="reasoning", role="lead", system="s", messages=USER)

    def offline(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("replay must not touch the network")

    player, sink = _gateway(profile, offline, tmp_path, "replay")
    again = await player.create(tier="reasoning", role="lead", system="s", messages=USER)
    assert again.model_dump() == first.model_dump()
    assert sink.calls[0].source == "replayed"

    with pytest.raises(CassetteMiss, match="re-record"):
        await player.create(tier="reasoning", role="lead", system="different", messages=USER)


# Structured output -----------------------------------------------------------------------------


class Verdict(BaseModel):
    service: str
    confidence: float = Field(ge=0, le=1)


async def test_structured_output_is_validated(tmp_path: Path) -> None:
    server = Server(
        _message([_tool_use("submit", {"service": "payment", "confidence": 0.8})], stop="tool_use")
    )
    gw, _ = _gateway(load_profile(ROUTES, "anthropic"), server, tmp_path)
    verdict = await gw.structured(
        tier="reasoning",
        role="lead",
        system="s",
        messages=USER,
        output=Verdict,
        tool_name="submit",
        tool_description="d",
    )
    assert verdict == Verdict(service="payment", confidence=0.8)
    schema = server.body()["tools"][0]["input_schema"]
    assert schema["additionalProperties"] is False
    assert "call the `submit` tool exactly once" in server.body()["system"][0]["text"]


async def test_structured_output_repairs_once_after_invalid_input(tmp_path: Path) -> None:
    server = Server(
        _message([_tool_use("submit", {"service": "payment", "confidence": 7})], stop="tool_use"),
        _message(
            [_tool_use("submit", {"service": "payment", "confidence": 0.7}, "toolu_2")],
            stop="tool_use",
        ),
    )
    gw, _ = _gateway(load_profile(ROUTES, "anthropic"), server, tmp_path)
    verdict = await gw.structured(
        tier="reasoning",
        role="lead",
        system="s",
        messages=USER,
        output=Verdict,
        tool_name="submit",
        tool_description="d",
    )
    assert verdict.confidence == 0.7
    repair = server.body(1)["messages"][-1]["content"][0]
    assert (repair["type"], repair["tool_use_id"], repair["is_error"]) == (
        "tool_result",
        "toolu_1",
        True,
    )


async def test_structured_output_gives_up_after_one_repair(tmp_path: Path) -> None:
    server = Server(_message([_text("I think payment.")]), _message([_text("Still payment.")]))
    gw, _ = _gateway(load_profile(ROUTES, "companion-session"), server, tmp_path)
    with pytest.raises(StructuredOutputError, match="no `submit` call"):
        await gw.structured(
            tier="reasoning",
            role="lead",
            system="s",
            messages=USER,
            output=Verdict,
            tool_name="submit",
            tool_description="d",
        )
    assert server.body(1)["messages"][-1]["content"][0]["type"] == "text"
