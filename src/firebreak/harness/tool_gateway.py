"""The only way an agent touches telemetry, and the only writer of evidence (D-013).

A call is validated before any backend sees it, bounded by a timeout and a token cap, and
fingerprinted: the same call twice returns the evidence already gathered instead of querying
again. Failures come back as errors the model can read and act on, never as evidence.

A backend that is down or slow is retried (timeouts and 5xx only, full-jitter backoff), and
each backend has a circuit breaker: once it's failing consistently, calls to it fail at once
and tell the agent to try another signal, instead of every investigator waiting out its own
timeouts. A tool that isn't read-only is refused: changes go through the action ledger.
"""

import asyncio
import hashlib
import json
import random
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ValidationError

from firebreak.domain.records import Evidence
from firebreak.harness.records import Tag, untagged
from firebreak.telemetry import metrics
from firebreak.telemetry.tracing import span
from firebreak.tools.normalize import approx_tokens
from firebreak.tools.specs import ToolContext, ToolSpec
from firebreak.tools.telemetry import TelemetryError


async def side_by_side[T](calls: Sequence[Coroutine[Any, Any, T]]) -> list[T]:
    """Run them at the same time; answers in the order asked. If one raises, the rest stop."""
    tasks = [asyncio.ensure_future(call) for call in calls]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()


class EvidenceSink(Protocol):
    def append(self, record: Evidence) -> None: ...


class EvidenceMiss(Exception):
    """Replaying a recorded run, a call asked for evidence the recording doesn't have."""


type ErrorKind = Literal[
    "unknown_tool", "invalid_args", "policy", "timeout", "unavailable", "bad_query", "too_large"
]
RETRYABLE: frozenset[ErrorKind] = frozenset({"timeout", "unavailable"})


@dataclass(frozen=True)
class ToolResult:
    evidence: Evidence | None = None
    error: str | None = None
    duplicate: bool = False
    kind: ErrorKind | None = None


@dataclass(frozen=True)
class _Fetched:
    tool: str
    args: dict[str, Any]
    fingerprint: str
    evidence: Evidence | None  # None when a recording doesn't have it


class Breaker:
    """Closed until FAILURES attempts in a row fail; then open for COOLDOWN_S, after which one
    probe is let through (half-open): success closes it, failure opens it again."""

    FAILURES = 5
    COOLDOWN_S = 30.0

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None

    def allows(self) -> bool:
        if self._opened_at is None:
            return True
        return self._clock() - self._opened_at >= self.COOLDOWN_S

    def record(self, ok: bool) -> None:
        if ok:
            self._failures, self._opened_at = 0, None
            return
        self._failures += 1
        if self._failures >= self.FAILURES or self._opened_at is not None:
            self._opened_at = self._clock()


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
        prior: Sequence[tuple[Evidence, str | None]] = (),
        tag: Tag = untagged,
        attempts: int = 3,
        backoff_s: float = 0.2,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """With `recorded`, no backend is ever called: each call is answered from the recorded
        evidence with the same fingerprint, and a call with none raises EvidenceMiss.

        `prior` is the evidence a resumed run already has, each with the task that fetched it:
        known, and not written again. A task re-running after a crash gets its own earlier
        fetches as if for the first time, as it did on its first attempt, so it sends the same
        requests; for every other task they are calls already made (D-069)."""
        self._specs = {s.name: s for s in specs}
        self._ctx = ctx
        self._sink = sink
        self._timeout_s = timeout_s
        self._recorded = None if recorded is None else {e.fingerprint: e for e in recorded}
        self._by_fingerprint: dict[str, Evidence] = {e.fingerprint: e for e, _ in prior}
        self._ids: set[str] = {e.id for e, _ in prior}
        self._earlier_attempt = {e.fingerprint: task for e, task in prior if task is not None}
        self._tag = tag
        self._attempts = attempts
        self._backoff_s = backoff_s
        self._sleep = sleep
        self._breakers = {s.backend: Breaker(clock) for s in specs}
        self._down: set[str] = set()
        self._asking: dict[str, asyncio.Lock] = {}
        self._unwritten: dict[str, Evidence] = {}  # fetched, and waiting for its turn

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

    def unavailable(self) -> tuple[str, ...]:
        """Backends whose latest call failed in a way only a recovery fixes: what this run
        can't see right now."""
        return tuple(sorted(self._down))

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

    async def call_all(self, calls: Sequence[tuple[str, Mapping[str, Any]]]) -> list[ToolResult]:
        """The calls of one reply. They query at the same time, and their evidence is written in
        the order asked, whichever answers first, so a run's record doesn't depend on timing."""
        done = [asyncio.Event() for _ in calls]

        async def one(i: int, name: str, args: Mapping[str, Any]) -> ToolResult:
            try:
                return await self.call(name, args, after=done[:i])
            finally:
                done[i].set()

        return await side_by_side([one(i, *call) for i, call in enumerate(calls)])

    async def call(
        self, name: str, args: Mapping[str, Any], *, after: Sequence[asyncio.Event] = ()
    ) -> ToolResult:
        async with span(name, "tool", args) as traced:
            started = time.perf_counter()
            fetched = await self._fetch(name, args)
            metrics.TOOL_LATENCY.labels(name).observe(time.perf_counter() - started)
            for earlier in after:
                await earlier.wait()
            result = fetched if isinstance(fetched, ToolResult) else self._settle(fetched)
            outcome = "error" if result.evidence is None else "ok"
            metrics.TOOL_CALLS.labels(name, outcome).inc()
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

    async def _fetch(self, name: str, args: Mapping[str, Any]) -> ToolResult | _Fetched:
        spec = self._specs.get(name)
        if spec is None:
            known = ", ".join(self._specs)
            return ToolResult(
                error=f"unknown tool {name!r}; available: {known}", kind="unknown_tool"
            )
        if not spec.read_only:
            return ToolResult(error=f"{name} changes a system; agents can only read", kind="policy")
        try:
            parsed = spec.args.model_validate(dict(args))
        except ValidationError as exc:
            return ToolResult(
                error=f"invalid arguments for {name}: {_describe(exc)}", kind="invalid_args"
            )

        canonical = parsed.model_dump(mode="json")
        fingerprint = hashlib.sha256(
            json.dumps({"tool": name, "args": canonical}, sort_keys=True).encode()
        ).hexdigest()
        if self._recorded is not None:
            return _Fetched(name, canonical, fingerprint, self._recorded.get(fingerprint))
        # Of two calls that are the same, the second waits for the first's answer
        async with self._asking.setdefault(fingerprint, asyncio.Lock()):
            evidence = self._by_fingerprint.get(fingerprint) or self._unwritten.get(fingerprint)
            if evidence is None:
                answer = await self._query(spec, parsed, canonical, fingerprint)
                if isinstance(answer, ToolResult):
                    return answer
                evidence = self._unwritten[fingerprint] = answer
        return _Fetched(name, canonical, fingerprint, evidence)

    def _settle(self, fetched: _Fetched) -> ToolResult:
        """Write what a call fetched, or say that the run already had it."""
        fingerprint, evidence = fetched.fingerprint, fetched.evidence
        self._unwritten.pop(fingerprint, None)
        if (prior := self._by_fingerprint.get(fingerprint)) is not None:
            fetched_by = self._earlier_attempt.get(fingerprint)
            if fetched_by is not None and fetched_by == self._tag()[1]:
                del self._earlier_attempt[fingerprint]  # from now on it is a repeat, as before
                return ToolResult(evidence=prior)
            return ToolResult(evidence=prior, duplicate=True)
        if evidence is None:
            asked = f"{fetched.tool} {json.dumps(fetched.args)}"
            raise EvidenceMiss(f"no recorded evidence for {asked}")
        self._sink.append(evidence)
        self._by_fingerprint[fingerprint] = evidence
        self._ids.add(evidence.id)
        return ToolResult(evidence=evidence)

    async def _query(
        self, spec: ToolSpec, parsed: BaseModel, canonical: dict[str, Any], fingerprint: str
    ) -> Evidence | ToolResult:
        name = spec.name
        started = time.perf_counter()
        summary = await self._run(spec, parsed)
        if isinstance(summary, ToolResult):
            return summary
        tokens = approx_tokens(summary)
        if tokens > spec.token_cap:
            return ToolResult(
                error=f"{name} returned ~{tokens} tokens, over its {spec.token_cap} cap; "
                "narrow the query (fewer series, a more specific selector)",
                kind="too_large",
            )
        return Evidence(
            id=f"ev-{fingerprint[:8]}",
            at=datetime.now(UTC),
            tool=name,
            args=canonical,
            fingerprint=fingerprint,
            latency_ms=round((time.perf_counter() - started) * 1000),
            tokens=tokens,
            summary=summary,
        )

    async def _run(self, spec: ToolSpec, parsed: Any) -> dict[str, Any] | ToolResult:
        result = await self._attempt(spec, parsed)
        backend = spec.backend or spec.name
        if not isinstance(result, ToolResult):
            self._down.discard(backend)
        elif result.kind in RETRYABLE:
            self._down.add(backend)
        return result

    async def _attempt(self, spec: ToolSpec, parsed: Any) -> dict[str, Any] | ToolResult:
        """The backend call, retried while it fails in a way that can pass."""
        breaker = self._breakers[spec.backend]
        failure = ToolResult(error=f"{spec.name} was not attempted", kind="unavailable")
        for attempt in range(self._attempts):
            if not breaker.allows():
                return ToolResult(
                    error=f"{spec.backend or spec.name} is unavailable (failing repeatedly); "
                    "try another signal",
                    kind="unavailable",
                )
            try:
                async with asyncio.timeout(self._timeout_s):
                    summary = await spec.run(self._ctx, parsed)
            except TimeoutError:
                failure = ToolResult(
                    error=f"{spec.name} timed out after {self._timeout_s:g} s", kind="timeout"
                )
            except TelemetryError as exc:
                failure = ToolResult(error=f"{spec.name} failed: {exc}", kind=exc.kind)
            else:
                breaker.record(ok=True)
                return summary
            if failure.kind not in RETRYABLE:
                return failure  # the query is wrong; asking again won't help
            breaker.record(ok=False)
            if attempt + 1 < self._attempts:
                # Full jitter: anywhere up to the exponential step, so retries don't line up
                await self._sleep(random.uniform(0, self._backoff_s * 2**attempt))  # noqa: S311
        return failure
