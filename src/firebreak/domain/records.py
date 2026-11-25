"""Records Firebreak keeps about its own work: one line per model call (D-045, D-047)."""

from datetime import datetime
from typing import Literal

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
