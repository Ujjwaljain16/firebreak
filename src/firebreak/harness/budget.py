"""Budget ledger v1: what a run has spent, and room reserved for the calls still in flight.

It wraps the model gateway's call sink, so every recorded model call counts, whichever agent
made it. Before a call, the gateway reserves its estimated size (input plus `max_tokens`).
Investigators run in parallel, so without reservations several of them could each see room
for one more call and together overshoot. A refused reservation raises `BudgetExceeded` before
anything is sent. Running out isn't a crash: the graph escalates with what it has found so far.
"""

import time
from collections.abc import Sequence
from dataclasses import dataclass

from firebreak.domain.records import LlmCall
from firebreak.harness.model_gateway import BudgetExceeded, CallSink
from firebreak.harness.records import Tag, untagged
from firebreak.telemetry import metrics

SOFT = 0.8  # from here on, the Lead is told to converge


@dataclass(frozen=True)
class Limits:
    max_calls: int = 60
    max_tokens: int = 400_000
    max_seconds: float = 900.0


class Budget:
    def __init__(
        self,
        inner: CallSink,
        limits: Limits | None = None,
        *,
        prior: Sequence[tuple[LlmCall, str | None]] = (),
        tag: Tag = untagged,
        spent_s: float = 0.0,
    ) -> None:
        """`prior` is what a resumed run had already spent, each call with the task that made
        it: counted, and not written again. `spent_s` is how long it had already worked.

        A task re-running after a crash re-sends exactly the requests of its first attempt.
        Those are counted once, not twice. Until it has re-sent them, they are hidden from that
        task, which sees the budget as it was when its first attempt started (D-069)."""
        self._inner = inner
        self.limits = limits or Limits()
        # Every attempt records its own calls, so after two deaths the same call can be in `prior`
        # twice. The first one is kept: its tokens are what the second attempt counted
        once = {(task, r.request_hash, r.outcome): r.tokens for r, task in reversed(prior)}
        self._calls = len(once)
        self._tokens = sum(once.values())
        self._tag = tag
        self._pending: dict[str | None, list[tuple[str, str, int]]] = {}
        for (task, request, outcome), tokens in once.items():
            self._pending.setdefault(task, []).append((request, outcome, tokens))
        self._held_calls = 0
        self._held_tokens = 0
        self._started = time.monotonic() - spent_s

    def _not_yet_repeated(self) -> list[tuple[str, str, int]]:
        task = self._tag()[1]
        return self._pending.get(task, []) if task is not None else []

    @property
    def calls(self) -> int:
        return self._calls - len(self._not_yet_repeated())

    @property
    def tokens(self) -> int:
        return self._tokens - sum(t for _, _, t in self._not_yet_repeated())

    def reserve(self, tokens: int) -> None:
        lim = self.limits
        if self.calls + self._held_calls + 1 > lim.max_calls:
            metrics.BUDGET_EXHAUSTED.labels("calls").inc()
            raise BudgetExceeded(f"model-call budget spent ({self.calls}/{lim.max_calls})")
        if self.tokens + self._held_tokens + tokens > lim.max_tokens:
            metrics.BUDGET_EXHAUSTED.labels("tokens").inc()
            raise BudgetExceeded(
                f"token budget spent ({self.tokens:,} used, {self._held_tokens:,} in flight, "
                f"{tokens:,} more asked, of {lim.max_tokens:,})"
            )
        if self.seconds >= lim.max_seconds:
            metrics.BUDGET_EXHAUSTED.labels("time").inc()
            raise BudgetExceeded(f"time budget spent ({lim.max_seconds:.0f} s)")
        self._held_calls += 1
        self._held_tokens += tokens

    def release(self, tokens: int) -> None:
        self._held_calls -= 1
        self._held_tokens -= tokens

    def append(self, record: LlmCall) -> None:
        pending = self._not_yet_repeated()
        repeat = next((e for e in pending if e[:2] == (record.request_hash, record.outcome)), None)
        if repeat is not None:
            pending.remove(repeat)  # the call its dead attempt made: counted already
        else:
            self._calls += 1
            self._tokens += record.tokens
        self._inner.append(record)

    @property
    def seconds(self) -> float:
        return time.monotonic() - self._started

    def exhausted(self) -> str | None:
        """Why the run must stop now, or None while there's budget left."""
        if self.calls >= self.limits.max_calls:
            return f"model-call budget spent ({self.calls}/{self.limits.max_calls})"
        if self.tokens >= self.limits.max_tokens:
            return f"token budget spent ({self.tokens:,}/{self.limits.max_tokens:,})"
        if self.seconds >= self.limits.max_seconds:
            return f"time budget spent ({self.seconds:.0f}/{self.limits.max_seconds:.0f} s)"
        return None

    def status(self) -> str:
        # No wall-clock time here: this goes into prompts, and a prompt that changes with how
        # long a run took never matches its recorded cassette on replay
        lim = self.limits
        status = (
            f"used {self.calls}/{lim.max_calls} model calls, "
            f"{self.tokens:,}/{lim.max_tokens:,} tokens"
        )
        if self.calls >= SOFT * lim.max_calls or self.tokens >= SOFT * lim.max_tokens:
            status += "; budget low: converge or escalate"
        return status
