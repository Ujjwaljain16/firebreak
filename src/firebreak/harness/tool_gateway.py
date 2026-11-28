"""The only way an agent touches telemetry, and the only writer of evidence (D-013).

A call is validated before any backend sees it, bounded by a timeout and a token cap, and
fingerprinted: the same call twice returns the evidence already gathered instead of querying
again. Failures come back as errors the model can read and act on, never as evidence.
Policy, retries and circuit breakers arrive in M3.
"""

import asyncio
import hashlib
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import ValidationError

from firebreak.domain.records import Evidence
from firebreak.telemetry.tracing import span
from firebreak.tools.normalize import approx_tokens
from firebreak.tools.specs import ToolContext, ToolSpec
from firebreak.tools.telemetry import TelemetryError


class EvidenceSink(Protocol):
    def append(self, record: Evidence) -> None: ...


class EvidenceMiss(Exception):
    """Replaying a recorded run, a call asked for evidence the recording doesn't have."""


@dataclass(frozen=True)
class ToolResult:
    evidence: Evidence | None = None
    error: str | None = None
    duplicate: bool = False


def _describe(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'arguments'}: {e['msg']}" for e in exc.errors()
    )


class ToolGateway:
    def __init__(
        self,
        specs: Sequence[ToolSpec],
        ctx: ToolContext,
        sink: EvidenceSink,
        *,
        timeout_s: float = 20.0,
        recorded: Sequence[Evidence] | None = None,
        prior: Sequence[Evidence] = (),
    ) -> None:
        """With `recorded`, no backend is ever called: each call is answered from the recorded
        evidence with the same fingerprint, and a call with none raises EvidenceMiss.

        `prior` is the evidence a resumed run already has: known, and not written again."""
        self._specs = {s.name: s for s in specs}
        self._ctx = ctx
        self._sink = sink
        self._timeout_s = timeout_s
        self._recorded = None if recorded is None else {e.fingerprint: e for e in recorded}
        self._by_fingerprint: dict[str, Evidence] = {e.fingerprint: e for e in prior}
        self._ids: set[str] = {e.id for e in prior}

    def tool_params(self) -> list[dict[str, Any]]:
        """Tool definitions in the shape the Messages API takes."""
        return [
            {
                "name": s.name,
                "description": s.description,
                "input_schema": s.args.model_json_schema(),
            }
            for s in self._specs.values()
        ]

    def has_evidence(self, evidence_id: str) -> bool:
        return evidence_id in self._ids

    def get(self, evidence_id: str) -> Evidence | None:
        return next((e for e in self._by_fingerprint.values() if e.id == evidence_id), None)

    async def replay(
        self, evidence_id: str
    ) -> Literal["match", "mismatch", "missing", "unavailable"]:
        """Re-run the query behind a piece of evidence and compare. Queries are pinned to the
        incident window, so honest evidence reproduces exactly. With recorded evidence there is
        no live backend to ask, so the answer is "unavailable", never "match"."""
        evidence = self.get(evidence_id)
        if evidence is None:
            return "missing"
        spec = self._specs.get(evidence.tool)
        if self._recorded is not None or spec is None:
            return "unavailable"
        try:
            async with asyncio.timeout(self._timeout_s):
                summary = await spec.run(self._ctx, spec.args.model_validate(evidence.args))
        except (TimeoutError, TelemetryError):
            return "unavailable"
        return "match" if summary == evidence.summary else "mismatch"

    async def call(self, name: str, args: Mapping[str, Any]) -> ToolResult:
        async with span(name, "tool", args) as traced:
            result = await self._call(name, args)
            if result.evidence is None:
                traced.finish({"error": result.error})
            else:
                traced.finish(
                    {
                        "evidence_id": result.evidence.id,
                        "duplicate": result.duplicate,
                        "summary": result.evidence.summary,
                    }
                )
            return result

    async def _call(self, name: str, args: Mapping[str, Any]) -> ToolResult:
        spec = self._specs.get(name)
        if spec is None:
            return ToolResult(error=f"unknown tool {name!r}; available: {', '.join(self._specs)}")
        try:
            parsed = spec.args.model_validate(dict(args))
        except ValidationError as exc:
            return ToolResult(error=f"invalid arguments for {name}: {_describe(exc)}")

        canonical = parsed.model_dump(mode="json")
        fingerprint = hashlib.sha256(
            json.dumps({"tool": name, "args": canonical}, sort_keys=True).encode()
        ).hexdigest()
        if (prior := self._by_fingerprint.get(fingerprint)) is not None:
            return ToolResult(evidence=prior, duplicate=True)
        if self._recorded is not None:
            evidence = self._recorded.get(fingerprint)
            if evidence is None:
                raise EvidenceMiss(f"no recorded evidence for {name} {json.dumps(canonical)}")
            return self._keep(evidence)

        started = time.perf_counter()
        try:
            async with asyncio.timeout(self._timeout_s):
                summary = await spec.run(self._ctx, parsed)
        except TimeoutError:
            return ToolResult(error=f"{name} timed out after {self._timeout_s:g} s")
        except TelemetryError as exc:
            return ToolResult(error=f"{name} failed: {exc}")

        tokens = approx_tokens(summary)
        if tokens > spec.token_cap:
            return ToolResult(
                error=f"{name} returned ~{tokens} tokens, over its {spec.token_cap} cap; "
                "narrow the query (fewer series, a more specific selector)"
            )
        evidence = Evidence(
            id=f"ev-{fingerprint[:8]}",
            at=datetime.now(UTC),
            tool=name,
            args=canonical,
            fingerprint=fingerprint,
            latency_ms=round((time.perf_counter() - started) * 1000),
            tokens=tokens,
            summary=summary,
        )
        return self._keep(evidence)

    def _keep(self, evidence: Evidence) -> ToolResult:
        self._sink.append(evidence)
        self._by_fingerprint[evidence.fingerprint] = evidence
        self._ids.add(evidence.id)
        return ToolResult(evidence=evidence)
