"""What a remediation proposes: one catalogued action with typed params (report §10.1, D-070)."""

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

type ActionType = Literal["rollback_deploy", "restart_service"]


class ProposedAction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    action_type: ActionType
    target_service: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    params: dict[str, str]
    # PromQL that is true while the incident lasts: recovered once it stays false
    recovery_query: str = Field(min_length=1)
    blast_radius: Literal["service"] = "service"
    reason: str = ""
    # The action this one puts back, when it's the undo of a fix that didn't help
    undoes: str | None = None

    @classmethod
    def create(
        cls,
        action_type: ActionType,
        target_service: str,
        params: dict[str, str],
        recovery_query: str,
        reason: str = "",
        undoes: str | None = None,
    ) -> "ProposedAction":
        key = json.dumps([action_type, target_service, params], sort_keys=True)
        return cls(
            id=f"act-{hashlib.sha256(key.encode()).hexdigest()[:12]}",
            action_type=action_type,
            target_service=target_service,
            params=params,
            recovery_query=recovery_query,
            reason=reason,
            undoes=undoes,
        )


class NoSafeAction(BaseModel):
    """Nothing in the catalogue fits; a person decides, with the reason in front of them."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: str
