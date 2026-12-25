"""Records Firebreak keeps about its own work: model calls and evidence (D-013, D-045, D-047)."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

type Tier = Literal["reasoning", "workhorse", "cheap"]


class LlmCall(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    at: datetime
    profile: str
    tier: Tier
    model: str
    role: str
    request_hash: str
    source: Literal["live", "recorded", "replayed"]
    outcome: Literal["ok", "refusal", "error"]
    stop_reason: str | None
    error: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # How far to trust the numbers: "estimated" usage or "subscription" billing never feed cost
    usage: Literal["measured", "estimated"]
    billing: Literal["metered", "subscription"]
    cost_usd: float | None
    latency_ms: int

    @property
    def tokens(self) -> int:
        """All the tokens of the call. `input_tokens` counts only what the cache didn't handle."""
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
            + self.output_tokens
        )


class Evidence(BaseModel):
    """One tool result a diagnosis can cite. Only the tool gateway creates these (D-013)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str  # ev-<fingerprint prefix>: the same call gives the same id, in any run
    at: datetime
    tool: str
    args: dict[str, Any]
    fingerprint: str
    latency_ms: int
    tokens: int  # approximate size of `summary`, what the model reads
    summary: dict[str, Any]
