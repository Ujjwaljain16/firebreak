"""Budget ledger v0: count what a run has spent and say when it has spent enough.

It wraps the model gateway's call sink, so every recorded model call counts, whichever agent made
it. Running out is not an error: the graph escalates with whatever it has found so far. Reserve
and commit accounting across concurrent runs comes with the durable harness (M4).
"""

import time
from collections.abc import Sequence
from dataclasses import dataclass

from firebreak.domain.records import LlmCall
from firebreak.harness.model_gateway import CallSink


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
        self._started = time.monotonic()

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
        return (
            f"used {self.calls}/{lim.max_calls} model calls, "
            f"{self.tokens:,}/{lim.max_tokens:,} tokens"
        )
