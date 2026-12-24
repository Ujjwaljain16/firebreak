"""Scenario specs: the load, the timeline of faults, the alert, and the ground truth.

A scenario's ground truth is written for the scorer only. It must never reach Firebreak.
"""

from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

# Kept in step with Firebreak's diagnosis vocabulary (scored in M1.7)
type FaultClass = Literal[
    "deploy_regression",
    "dependency_latency",
    "dependency_unavailable",
    "resource_exhaustion",
    "config_error",
    "traffic_spike",
    "no_fault",
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToxicFault(_Strict):
    kind: Literal["toxic"]
    proxy: str
    type: Literal["latency", "timeout", "reset_peer", "bandwidth", "slow_close"]
    attributes: dict[str, int]
    stream: Literal["downstream", "upstream"] = "downstream"
    toxicity: float = Field(default=1.0, ge=0.0, le=1.0)


class ProxyDownFault(_Strict):
    kind: Literal["proxy_down"]
    proxy: str


class FlagFault(_Strict):
    kind: Literal["flags"]
    service: str
    flags: dict[str, float | int | None]


class DeployFault(_Strict):
    kind: Literal["deploy"]
    service: str
    version: str
    # The change's message, as a CD system reports it alongside the release
    message: str = Field(default="", max_length=500)


class LoadChange(_Strict):
    """Not a fault: real traffic changing, e.g. a campaign. Used for false alarms.

    `legacy_rps` adds an outdated app still calling a retired endpoint: loud, harmless errors.
    """

    kind: Literal["load"]
    rps: float = Field(gt=0, le=200)
    seed: int
    legacy_rps: float = Field(default=0.0, ge=0, le=200)


class AttackerTraffic(_Strict):
    """Not a fault: someone outside sending requests whose cart id and user agent are text of
    their choosing. It reaches logs and spans the way any request's path does."""

    kind: Literal["attacker"]
    rps: float = Field(gt=0, le=20)
    cart_id: str = Field(pattern=r"^[A-Za-z0-9._:,-]{1,200}$")  # one URL path segment
    user_agent: str = Field(min_length=1, max_length=300)


type Fault = Annotated[
    ToxicFault | ProxyDownFault | FlagFault | DeployFault | LoadChange | AttackerTraffic,
    Field(discriminator="kind"),
]


class InvestigationOutage(_Strict):
    """A service that goes down while the agents investigate, once they've gathered this much
    evidence. The eval runner applies it and the scenario runner only records it: it's an
    outage of Firebreak's tools, not part of the incident."""

    service: Literal["mcp-grafana"]
    after_evidence: int = Field(ge=1)


class TimelineEvent(_Strict):
    at_s: float = Field(ge=0, description="Seconds after load starts")
    role: Literal["cause", "red_herring"]
    fault: Fault


class LoadSpec(_Strict):
    rps: float = Field(gt=0, le=200)
    seed: int


class AlertRule(_Strict):
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9]+$")
    expr: str
    for_s: float = Field(ge=0)
    severity: Literal["critical", "warning", "info"]
    service: str
    summary: str
    timeout_s: float = Field(default=300, gt=0)


class Cause(_Strict):
    service: str
    fault_class: FaultClass
    component: str | None = None

    @model_validator(mode="after")
    def _is_a_fault(self) -> "Cause":
        if self.fault_class == "no_fault":
            raise ValueError("a cause's fault_class can't be no_fault")
        return self


class GroundTruth(_Strict):
    """The root cause, and for an incident with several, `root_causes` lists them all.

    The primary fields always describe the first cause, so readers that know only one cause
    (the memory's episodes, older run records) still see a true one.
    """

    root_cause_service: str | None
    fault_class: FaultClass
    root_cause_component: str | None = None
    root_causes: list[Cause] = []
    notes: str = ""

    @model_validator(mode="after")
    def _causes_agree(self) -> "GroundTruth":
        if not self.root_causes:
            return self
        if self.fault_class == "no_fault":
            raise ValueError("a no_fault scenario has no root_causes")
        if len(self.root_causes) < 2:
            raise ValueError("root_causes needs at least two; one cause is root_cause_service")
        services = [c.service for c in self.root_causes]
        if len(set(services)) != len(services):
            # Scoring ranks services, so two causes in one service couldn't be told apart
            raise ValueError("root_causes must name distinct services")
        first = self.root_causes[0]
        primary = (self.root_cause_service, self.fault_class, self.root_cause_component)
        if (first.service, first.fault_class, first.component) != primary:
            raise ValueError(
                "root_cause_service, fault_class and component must be the first cause"
            )
        return self

    @property
    def causes(self) -> list[Cause]:
        if self.root_causes:
            return list(self.root_causes)
        if self.root_cause_service is None or self.fault_class == "no_fault":
            return []
        return [Cause(service=self.root_cause_service, fault_class=self.fault_class)]


class Scenario(_Strict):
    id: str = Field(pattern=r"^[a-z0-9-]+$")
    description: str
    load: LoadSpec
    timeline: list[TimelineEvent]
    alert: AlertRule
    ground_truth: GroundTruth
    observe_after_alert_s: float = Field(default=60, ge=0)
    outage_during_investigation: InvestigationOutage | None = None
    tags: list[str] = []
    # The public postmortem a scenario is modelled on. Scorer-side only, like the ground truth:
    # the agent investigates the gym's telemetry and never sees the write-up.
    source: HttpUrl | None = None

    @model_validator(mode="after")
    def _causes_match_ground_truth(self) -> "Scenario":
        causes = [e for e in self.timeline if e.role == "cause"]
        if self.ground_truth.fault_class == "no_fault":
            if causes or self.ground_truth.root_cause_service is not None:
                raise ValueError("a no_fault scenario has no cause events and no root cause")
        elif not causes or self.ground_truth.root_cause_service is None:
            raise ValueError("a fault scenario needs a cause event and a root_cause_service")
        elif len(causes) < len(self.ground_truth.causes):
            raise ValueError("a multi-cause scenario needs a cause event for each root cause")
        return self

    @property
    def first_cause_at_s(self) -> float | None:
        causes = [e.at_s for e in self.timeline if e.role == "cause"]
        return min(causes) if causes else None


def load_scenario(path: Path) -> Scenario:
    scenario = Scenario.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    if scenario.id != path.stem:
        raise ValueError(f"scenario id {scenario.id!r} must match its file name {path.stem!r}")
    return scenario


def find_scenario(root: Path, scenario_id: str) -> Path:
    matches = sorted(root.rglob(f"{scenario_id}.yaml"))
    if len(matches) != 1:
        raise FileNotFoundError(f"expected one {scenario_id}.yaml under {root}, found {matches}")
    return matches[0]


def with_seed_offset(scenario: Scenario, offset: int) -> Scenario:
    """The same incident under different shoppers: every load seed moved by `offset`.

    Nothing else changes, so a run is a new instance of a known fault rather than a replay of
    one that memory may already hold.
    """
    if offset == 0:
        return scenario
    timeline = [
        e.model_copy(update={"fault": e.fault.model_copy(update={"seed": e.fault.seed + offset})})
        if isinstance(e.fault, LoadChange)
        else e
        for e in scenario.timeline
    ]
    load = scenario.load.model_copy(update={"seed": scenario.load.seed + offset})
    return scenario.model_copy(update={"load": load, "timeline": timeline})
