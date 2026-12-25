"""The tool loop every agent runs: call the model, run the tools it asks for, until it submits.

Agents differ only in their prompt, which tools they may use, and what they submit. A
submission is accepted only if the agent's `accept` check passes; one rejection is sent back
for repair, a second ends the loop. Tool results go back as evidence ids plus summaries, so
whatever an agent claims can be checked against evidence the run really gathered.
"""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from firebreak.domain.records import Tier
from firebreak.graph import spotlight
from firebreak.harness.model_gateway import (
    NO_ANSWER,
    BudgetExceeded,
    MessageParam,
    ModelGateway,
    ToolParam,
)
from firebreak.harness.tool_gateway import ToolGateway, ToolResult


class InvestigationError(Exception):
    """An agent's loop ended without an acceptable submission."""


class NoAnswer(InvestigationError):
    """The model refused the request, or couldn't take one this long."""


class OutOfSteps(InvestigationError):
    """The step budget ran out before a submission."""


@dataclass(frozen=True)
class Submit[T]:
    """How an agent finishes: the tool it calls, and the check its payload must pass."""

    tool: dict[str, Any]
    accept: Callable[[Mapping[str, Any]], T | str]  # the result, or why it was rejected

    @property
    def name(self) -> str:
        return str(self.tool["name"])


def user(content: str | list[dict[str, Any]]) -> MessageParam:
    return cast(MessageParam, {"role": "user", "content": content})


def _result(tool_use_id: str, content: str, *, error: bool = False) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_use_id, "content": content}
    return block | {"is_error": True} if error else block


async def tool_loop[T](
    *,
    model: ModelGateway,
    tools: ToolGateway,
    role: str,
    system: str,
    opening: str,
    submit: Submit[T],
    max_steps: int,
    allowed: Sequence[str] | None = None,
    tier: Tier = "workhorse",
) -> T:
    """Run one agent to a submission. `allowed` limits which of the gateway's tools it gets."""
    offered = [p for p in tools.tool_params() if allowed is None or p["name"] in allowed]
    tool_params = cast(list[ToolParam], [*offered, submit.tool])
    usable = {p["name"] for p in offered}
    messages: list[MessageParam] = [user(opening)]
    nudged = rejected = False

    def unusable(use_id: str, name: str) -> dict[str, Any]:
        return _result(use_id, f"tool {name!r} is not available to you", error=True)

    def answer(use_id: str, outcome: ToolResult) -> dict[str, Any]:
        if outcome.evidence is None:
            return _result(use_id, outcome.error or "failed", error=True)
        body = {"evidence_id": outcome.evidence.id, "summary": outcome.evidence.summary}
        if outcome.duplicate:
            body["note"] = "same call as before; this is the evidence already gathered"
        return _result(use_id, spotlight.data(json.dumps(body, separators=(",", ":"))))

    for step in range(max_steps):
        try:
            reply = await model.create(
                tier=tier,
                role=role,
                system=spotlight.system(system),
                messages=messages,
                tools=tool_params,
                max_tokens=4000,
                continues=step + 1 < max_steps,
            )
        except BudgetExceeded as exc:
            raise InvestigationError(str(exc)) from exc
        except NO_ANSWER as exc:
            raise NoAnswer(str(exc)) from exc
        content: list[dict[str, Any]] = []
        uses: list[tuple[str, str, dict[str, Any]]] = []
        for block in reply.content:
            if block.type == "text":
                content.append({"type": "text", "text": block.text})
            elif block.type == "tool_use":
                content.append(
                    {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
                )
                uses.append((block.id, block.name, cast(dict[str, Any], block.input)))
        messages.append(cast(MessageParam, {"role": "assistant", "content": content}))

        if not uses:
            if nudged:
                raise InvestigationError(f"the model stopped without calling {submit.name}")
            nudged = True
            messages.append(user(f"Use the tools, then call {submit.name}."))
            continue

        results: list[dict[str, Any]] = []
        if all(name != submit.name for _, name, _ in uses):
            calls = [(name, payload) for _, name, payload in uses if name in usable]
            outcomes = iter(await tools.call_all(calls))
            results = [
                answer(use_id, next(outcomes)) if name in usable else unusable(use_id, name)
                for use_id, name, _ in uses
            ]
            uses = []
        for use_id, name, payload in uses:
            if name == submit.name:
                verdict = submit.accept(payload)
                if not isinstance(verdict, str):
                    return verdict
                if rejected:
                    raise InvestigationError(f"submission rejected twice: {verdict}")
                rejected = True
                results.append(_result(use_id, verdict, error=True))
                continue
            if name in usable:
                results.append(answer(use_id, await tools.call(name, payload)))
            else:
                results.append(unusable(use_id, name))

        if step == max_steps - 2:
            results.append(
                {"type": "text", "text": f"One model call left: call {submit.name} now."}
            )
        messages.append(user(results))

    raise OutOfSteps(f"no submission within {max_steps} model calls")
