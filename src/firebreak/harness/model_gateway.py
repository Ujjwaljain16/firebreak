"""The only place Firebreak talks to a model provider (decisions.md D-005, D-017, D-047).

Every call goes through `ModelGateway.create`, so routing, cassettes, refusal handling and the
per-call record (`LlmCall`) are uniform. `structured` asks for a Pydantic model back through a
tool call and validates it, with one repair attempt.
"""

import hashlib
import json
import os
import time
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, cast, runtime_checkable

import anthropic
from anthropic.types import (
    CacheControlEphemeralParam,
    Message,
    MessageParam,
    TextBlockParam,
    ToolParam,
    Usage,
)
from anthropic.types.beta import BetaMessage, BetaUsage
from pydantic import BaseModel, ValidationError

from firebreak.domain.records import LlmCall, Tier
from firebreak.telemetry import metrics
from firebreak.telemetry.tracing import span

type AnyMessage = Message | BetaMessage
type CassetteMode = Literal["replay", "record", "live"]

TIERS: tuple[Tier, ...] = ("reasoning", "workhorse", "cheap")
DEFAULT_MAX_TOKENS = 16_000
# Server-side refusal fallbacks exist for these models; Haiku 5.5 has none
FALLBACK_MODELS = frozenset(
    {
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-opus-5",
        "claude-fable-5-2",
        "claude-fable-5-1",
    }
)
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ModelGatewayError(Exception):
    pass


class CassetteMiss(ModelGatewayError):
    """Replay mode found no recording for this exact request (D-018)."""


class ModelCallError(ModelGatewayError):
    def __init__(self, message: str, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


class PromptTooLong(ModelCallError):
    pass


class ModelRefusal(ModelGatewayError):
    def __init__(self, category: str | None) -> None:
        super().__init__(f"model refused (category: {category})")
        self.category = category


class StructuredOutputError(ModelGatewayError):
    pass


# This request got no answer, though the next one might. Any other failed call (an outage, a
# wrong key, an unknown model) would fail the next one too, so the run stops on it
NO_ANSWER = (ModelRefusal, StructuredOutputError, PromptTooLong)


# Configuration --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Profile:
    name: str
    tiers: dict[str, str]
    usage: Literal["measured", "estimated"]
    billing: Literal["metered", "subscription"]
    max_retries: int
    timeout_s: float
    strict_tools: bool
    refusal_fallbacks: bool
    prompt_caching: bool = False
    base_url: str | None = None
    api_key_file: str | None = None

    def model_for(self, tier: Tier) -> str:
        return self.tiers[tier]

    def api_key(self) -> str | None:
        """Read at call time so a rotated local token is picked up; None lets the SDK resolve."""
        if self.api_key_file is None:
            return None
        return Path(self.api_key_file).expanduser().read_text(encoding="utf-8").strip()


def load_profile(path: Path, name: str | None = None) -> Profile:
    data: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    profiles: dict[str, dict[str, Any]] = data["profiles"]
    chosen = name or os.environ.get("FIREBREAK_MODEL_PROFILE") or str(data["default_profile"])
    if chosen not in profiles:
        raise ValueError(f"unknown model profile {chosen!r}; known: {sorted(profiles)}")
    raw = profiles[chosen]
    tiers: dict[str, str] = raw["tiers"]
    missing = set(TIERS) - set(tiers)
    if missing:
        raise ValueError(f"profile {chosen!r} has no model for tiers {sorted(missing)}")
    return Profile(
        name=chosen,
        tiers=tiers,
        usage=raw["usage"],
        billing=raw["billing"],
        max_retries=int(raw["max_retries"]),
        timeout_s=float(raw["timeout_s"]),
        strict_tools=bool(raw["strict_tools"]),
        refusal_fallbacks=bool(raw["refusal_fallbacks"]),
        prompt_caching=bool(raw.get("prompt_caching", False)),
        base_url=raw.get("base_url"),
        api_key_file=raw.get("api_key_file"),
    )


@dataclass(frozen=True)
class Prices:
    per_million: dict[str, dict[str, float]] = field(default_factory=dict[str, dict[str, float]])

    @classmethod
    def load(cls, path: Path) -> "Prices":
        data: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
        return cls(per_million=data.get("models", {}))

    def cost(self, model: str, usage: anthropic.types.Usage) -> float | None:
        price = self.per_million.get(model)
        if price is None:
            return None
        tokens = {
            "input": usage.input_tokens,
            "output": usage.output_tokens,
            "cache_read": usage.cache_read_input_tokens or 0,
            "cache_write": usage.cache_creation_input_tokens or 0,
        }
        return round(sum(price[k] * n for k, n in tokens.items()) / 1_000_000, 6)


# Recording ------------------------------------------------------------------------------------


class CallSink(Protocol):
    def append(self, record: LlmCall) -> None: ...


class BudgetExceeded(Exception):
    """A model call was refused before it was sent: the run has spent its budget."""


@runtime_checkable
class Reserving(Protocol):
    """A sink that is also a budget: room is reserved before a call and released after it."""

    def reserve(self, tokens: int) -> None: ...

    def release(self, tokens: int) -> None: ...


def _estimate(
    system: str, messages: Sequence[MessageParam], tools: Sequence[ToolParam], max_tokens: int
) -> int:
    # About 4 characters per token for the input, plus the most the reply may use
    sent = json.dumps([system, _jsonable(list(messages)), _jsonable(list(tools))], default=str)
    return len(sent) // 4 + max_tokens


def _prompt_tokens(usage: Usage | BetaUsage) -> int:
    """Everything sent: the API's `input_tokens` leaves out what the cache read or wrote."""
    return (
        usage.input_tokens
        + (usage.cache_read_input_tokens or 0)
        + (usage.cache_creation_input_tokens or 0)
    )


def _jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in cast(dict[Any, Any], value).items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in cast(Sequence[Any], value)]
    return value


def request_hash(request: dict[str, Any]) -> str:
    canonical = json.dumps(_jsonable(request), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:24]


class Cassettes:
    """One JSON file per request hash: the request (for reading diffs) and the response."""

    def __init__(self, root: Path, mode: CassetteMode) -> None:
        self.root = root
        self.mode: CassetteMode = mode

    @classmethod
    def from_env(cls, root: Path) -> "Cassettes":
        mode = os.environ.get("FIREBREAK_CASSETTES", "live")
        if mode not in ("replay", "record", "live"):
            raise ValueError(f"FIREBREAK_CASSETTES must be replay, record or live, not {mode!r}")
        return cls(root, mode)

    def load(self, key: str) -> AnyMessage:
        path = self.root / f"{key}.json"
        if not path.exists():
            raise CassetteMiss(
                f"no cassette {path.name}; re-record with FIREBREAK_CASSETTES=record"
            )
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        model = BetaMessage if data["kind"] == "beta" else Message
        return model.model_validate(data["response"])

    def save(self, key: str, request: dict[str, Any], message: AnyMessage) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload = {
            "kind": "beta" if isinstance(message, BetaMessage) else "message",
            "request": _jsonable(request),
            "response": message.model_dump(mode="json"),
        }
        (self.root / f"{key}.json").write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n"
        )


# Gateway --------------------------------------------------------------------------------------


def strict_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema with additionalProperties: false on every object (strict tools)."""

    def close(node: Any) -> Any:
        if isinstance(node, dict):
            node = {k: close(v) for k, v in cast(dict[str, Any], node).items()}
            if node.get("type") == "object" or "properties" in node:
                node["additionalProperties"] = False
            return node
        if isinstance(node, list):
            return [close(v) for v in cast(list[Any], node)]
        return node

    return close(model.model_json_schema())


class ModelGateway:
    def __init__(
        self,
        profile: Profile,
        sink: CallSink,
        cassettes: Cassettes,
        prices: Prices | None = None,
        client: anthropic.AsyncAnthropic | None = None,
    ) -> None:
        self._profile = profile
        self._sink = sink
        self._cassettes = cassettes
        self._prices = prices or Prices()
        self._client = client

    async def aclose(self) -> None:
        """Close the HTTP client while its event loop still runs; left to the garbage collector,
        it tries after asyncio.run has closed the loop and fails noisily."""
        if self._client is not None:
            await self._client.close()

    def _get_client(self) -> anthropic.AsyncAnthropic:
        if self._client is None:
            self._client = anthropic.AsyncAnthropic(
                api_key=self._profile.api_key(),
                base_url=self._profile.base_url,
                max_retries=self._profile.max_retries,
                timeout=self._profile.timeout_s,
            )
        return self._client

    async def create(
        self,
        *,
        tier: Tier,
        role: str,
        system: str,
        messages: Sequence[MessageParam],
        tools: Sequence[ToolParam] = (),
        max_tokens: int = DEFAULT_MAX_TOKENS,
        continues: bool = False,
    ) -> AnyMessage:
        """`continues` says a later call is likely to send these messages again with more after
        them, so they are worth caching. A cache write costs more than plain input."""
        model = self._profile.model_for(tier)
        async with span(
            f"model:{role}",
            "llm",
            {"system": system, "messages": _jsonable(list(messages))},
            metadata={"ls_provider": "anthropic", "ls_model_name": model, "tier": tier},
        ) as traced:
            reserved = 0
            if isinstance(self._sink, Reserving):
                reserved = _estimate(system, messages, tools, max_tokens)
                self._sink.reserve(reserved)  # raises BudgetExceeded: nothing is sent
            try:
                message = await self._create(
                    tier, role, system, messages, tools, max_tokens, continues
                )
            finally:
                if isinstance(self._sink, Reserving):
                    self._sink.release(reserved)
            prompt = _prompt_tokens(message.usage)
            traced.finish(
                {
                    "content": [block.model_dump(mode="json") for block in message.content],
                    "stop_reason": message.stop_reason,
                    "usage_metadata": {
                        "input_tokens": prompt,
                        "output_tokens": message.usage.output_tokens,
                        "total_tokens": prompt + message.usage.output_tokens,
                        "input_token_details": {
                            "cache_read": message.usage.cache_read_input_tokens or 0,
                            "cache_creation": message.usage.cache_creation_input_tokens or 0,
                        },
                    },
                }
            )
            return message

    async def _create(
        self,
        tier: Tier,
        role: str,
        system: str,
        messages: Sequence[MessageParam],
        tools: Sequence[ToolParam],
        max_tokens: int,
        continues: bool,
    ) -> AnyMessage:
        model = self._profile.model_for(tier)
        sent_tools = [
            cast(ToolParam, {**tool, "strict": True}) if self._profile.strict_tools else tool
            for tool in tools
        ]
        fallbacks = self._profile.refusal_fallbacks and model in FALLBACK_MODELS
        request: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": list(messages),
            "tools": sent_tools,
            "fallbacks": fallbacks,
        }
        key = request_hash(request)
        started = time.perf_counter()
        source: Literal["live", "recorded", "replayed"] = "live"

        try:
            if self._cassettes.mode == "replay":
                message = self._cassettes.load(key)
                source = "replayed"
            else:
                message = await self._call(
                    model,
                    system,
                    list(messages),
                    sent_tools,
                    max_tokens,
                    fallbacks,
                    role,
                    continues,
                )
                if self._cassettes.mode == "record":
                    self._cassettes.save(key, request, message)
                    source = "recorded"
        except ModelCallError as exc:
            self._record(tier, model, role, key, source, started, outcome="error", error=str(exc))
            raise

        if message.stop_reason == "refusal":
            category = (
                getattr(message.stop_details, "category", None) if message.stop_details else None
            )
            self._record(
                tier, model, role, key, source, started, message=message, outcome="refusal"
            )
            raise ModelRefusal(category)
        self._record(tier, model, role, key, source, started, message=message, outcome="ok")
        return message

    async def _call(
        self,
        model: str,
        system: str,
        messages: list[MessageParam],
        tools: list[ToolParam],
        max_tokens: int,
        fallbacks: bool,
        role: str,
        continues: bool,
    ) -> AnyMessage:
        client = self._get_client()
        headers = {"X-Agent-Name": f"firebreak/{role}"}
        # Added after the request was hashed: caching changes the price, not the answer, so
        # recordings made without it still match.
        # The mark on the system prompt covers the tools too, which every run of a role shares.
        caching = self._profile.prompt_caching
        sent_system: str | list[TextBlockParam] = (
            [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
            if caching
            else system
        )
        conversation: CacheControlEphemeralParam | anthropic.Omit = (
            {"type": "ephemeral"} if caching and continues else anthropic.omit
        )
        try:
            if fallbacks:
                return await client.beta.messages.create(
                    model=model,
                    max_tokens=max_tokens,
                    system=cast(Any, sent_system),
                    messages=cast(Any, messages),
                    cache_control=conversation,
                    tools=cast(Any, tools) if tools else anthropic.omit,
                    betas=[FALLBACK_BETA],
                    fallbacks="default",
                    extra_headers=headers,
                )
            return await client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=sent_system,
                messages=messages,
                cache_control=conversation,
                tools=tools if tools else anthropic.omit,
                extra_headers=headers,
            )
        except (anthropic.APIConnectionError, anthropic.RateLimitError) as exc:
            raise ModelCallError(f"{type(exc).__name__}: {exc}", retryable=True) from exc
        except anthropic.APIStatusError as exc:
            if exc.status_code == 413 or "prompt is too long" in exc.message:
                raise PromptTooLong(
                    f"HTTP {exc.status_code}: {exc.message}", retryable=False
                ) from exc
            retryable = exc.status_code >= 500
            raise ModelCallError(f"HTTP {exc.status_code}: {exc.message}", retryable) from exc

    def _record(
        self,
        tier: Tier,
        model: str,
        role: str,
        key: str,
        source: Literal["live", "recorded", "replayed"],
        started: float,
        *,
        outcome: Literal["ok", "refusal", "error"],
        message: AnyMessage | None = None,
        error: str | None = None,
    ) -> None:
        usage = message.usage if message is not None else None
        trusted = self._profile.usage == "measured" and self._profile.billing == "metered"
        self._sink.append(
            LlmCall(
                at=datetime.now(UTC),
                profile=self._profile.name,
                tier=tier,
                model=model,
                role=role,
                request_hash=key,
                source=source,
                outcome=outcome,
                stop_reason=message.stop_reason if message is not None else None,
                error=error,
                input_tokens=usage.input_tokens if usage else 0,
                output_tokens=usage.output_tokens if usage else 0,
                cache_read_tokens=(usage.cache_read_input_tokens or 0) if usage else 0,
                cache_write_tokens=(usage.cache_creation_input_tokens or 0) if usage else 0,
                usage=self._profile.usage,
                billing=self._profile.billing,
                cost_usd=(
                    self._prices.cost(model, cast(anthropic.types.Usage, usage))
                    if usage is not None and trusted
                    else None
                ),
                latency_ms=round((time.perf_counter() - started) * 1000),
            )
        )
        metrics.LLM_CALLS.labels(role, model, outcome).inc()
        if usage is not None:
            for kind, n in (
                ("input", usage.input_tokens),
                ("output", usage.output_tokens),
                ("cache_read", usage.cache_read_input_tokens or 0),
                ("cache_write", usage.cache_creation_input_tokens or 0),
            ):
                metrics.LLM_TOKENS.labels(role, model, kind).inc(n)

    async def structured[T: BaseModel](
        self,
        *,
        tier: Tier,
        role: str,
        system: str,
        messages: Sequence[MessageParam],
        output: type[T],
        tool_name: str,
        tool_description: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
    ) -> T:
        """Ask for `output` through a tool call. Forced tool_choice is a 400 on current models,
        so the prompt asks for the call and one repair round handles a miss or invalid input."""
        tool = cast(
            ToolParam,
            {
                "name": tool_name,
                "description": tool_description,
                "input_schema": strict_schema(output),
            },
        )
        instruction = f"\n\nWhen you have your answer, call the `{tool_name}` tool exactly once."
        convo: list[MessageParam] = list(messages)
        problem = ""
        for _ in range(2):
            message = await self.create(
                tier=tier,
                role=role,
                system=system + instruction,
                messages=convo,
                tools=[tool],
                max_tokens=max_tokens,
            )
            call = next(
                (b for b in message.content if b.type == "tool_use" and b.name == tool_name), None
            )
            feedback: dict[str, Any]
            if call is None:
                problem = f"no `{tool_name}` call in the reply"
                feedback = {
                    "type": "text",
                    "text": f"Call the `{tool_name}` tool with your answer.",
                }
            else:
                try:
                    return output.model_validate(call.input)
                except ValidationError as exc:
                    problem = f"invalid `{tool_name}` input: {exc}"
                    feedback = {
                        "type": "tool_result",
                        "tool_use_id": call.id,
                        "content": f"Invalid input: {exc}\nCall `{tool_name}` again, corrected.",
                        "is_error": True,
                    }
            convo = [
                *convo,
                cast(MessageParam, {"role": "assistant", "content": message.content}),
                cast(MessageParam, {"role": "user", "content": [feedback]}),
            ]
        raise StructuredOutputError(problem)
