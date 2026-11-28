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

SOFT = 0.8  # from here on, the Lead is told to converge


@dataclass(frozen=True)
class Limits:
    max_calls: int = 60
    max_tokens: int = 400_000
    max_seconds: float = 900.0


class Budget:
    def __init__(
        self, inner: CallSink, limits: Limits | None = None, *, prior: Sequence[LlmCall] = ()
    ) -> None:
        """`prior` is what a resumed run had already spent: counted, and not written again."""
        self._inner = inner
        self.limits = limits or Limits()
        self.calls = len(prior)
        self.tokens = sum(r.input_tokens + r.output_tokens for r in prior)
        self._held_calls = 0
        self._held_tokens = 0
        self._started = time.monotonic()

    def reserve(self, tokens: int) -> None:
        lim = self.limits
        if self.calls + self._held_calls + 1 > lim.max_calls:
            raise BudgetExceeded(f"model-call budget spent ({self.calls}/{lim.max_calls})")
        if self.tokens + self._held_tokens + tokens > lim.max_tokens:
            raise BudgetExceeded(
                f"token budget spent ({self.tokens:,} used, {self._held_tokens:,} in flight, "
                f"{tokens:,} more asked, of {lim.max_tokens:,})"
            )
        if self.seconds >= lim.max_seconds:
            raise BudgetExceeded(f"time budget spent ({lim.max_seconds:.0f} s)")
        self._held_calls += 1
        self._held_tokens += tokens

    def release(self, tokens: int) -> None:
        self._held_calls -= 1
        self._held_tokens -= tokens

    def append(self, record: LlmCall) -> None:
        self.calls += 1
        self.tokens += record.input_tokens + record.output_tokens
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
