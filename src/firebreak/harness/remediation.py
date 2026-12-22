"""Remediation: the Planner's rules, and the stage that carries a proposal to a verified fix
(D-070, D-093).

The Planner maps a diagnosed fault class to at most one catalogued action, or nothing. A rule
is safer than an agent while each class has one fix (D-093). A deploy regression of a service
that deployed before the alert fired is rolled back; a service that has exhausted a resource
is restarted. Either needs a way to tell whether the fix worked, the alert's own expression,
before it proposes anything.

The stage then takes the proposal through policy, an approval when one is needed, the action
ledger and a recovery check. It is called again each time the run is claimed, and it carries on
from the ledger, so nothing is planned, asked or done twice.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import Engine

from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.remediation import NoSafeAction, ProposedAction
from firebreak.harness import ledger, policy
from firebreak.harness.policy import Environment
from firebreak.harness.run_events import RunEvents
from firebreak.harness.scheduler import Outcome, Run, Terminal
from firebreak.memory import runbooks
from firebreak.tools.actions import Actuator, Deployer, Rollback


def alert_expression(alert: Mapping[str, Any]) -> str | None:
    """The alert's PromQL, from its generator URL as Prometheus and the gym write it."""
    for item in alert.get("alerts", []):
        query = parse_qs(urlsplit(str(item.get("generatorURL", ""))).query)
        if exprs := query.get("g0.expr"):
            return exprs[0]
    return None


def _fired_at(alert: Mapping[str, Any]) -> float:
    return min(datetime.fromisoformat(a["startsAt"]).timestamp() for a in alert.get("alerts", []))


def plan(
    diagnosis: Diagnosis, deploys: Sequence[Mapping[str, Any]], alert: Mapping[str, Any]
) -> ProposedAction | NoSafeAction:
    if diagnosis.status != "diagnosed" or not diagnosis.hypotheses:
        return NoSafeAction(reason=f"the incident was not diagnosed ({diagnosis.status})")
    top = diagnosis.hypotheses[0]
    if top.fault_class == "resource_exhaustion":
        recovery = alert_expression(alert)
        if recovery is None:
            return NoSafeAction(reason="the alert carries no expression to check recovery against")
        return ProposedAction.create(
            "restart_service",
            top.service,
            {},
            recovery,
            reason=f"{top.service} has exhausted a resource; a restart frees what it holds",
        )
    if top.fault_class != "deploy_regression":
        return NoSafeAction(reason=f"no catalogued fix for {top.fault_class} at {top.service}")
    fired = _fired_at(alert)
    candidates = [d for d in deploys if d.get("service") == top.service and d["at"] <= fired]
    if not candidates:
        return NoSafeAction(reason=f"no deploy of {top.service} before the alert to roll back")
    latest = max(candidates, key=lambda d: d["at"])
    recovery = alert_expression(alert)
    if recovery is None:
        return NoSafeAction(reason="the alert carries no expression to check recovery against")
    return ProposedAction.create(
        "rollback_deploy",
        top.service,
        {"from_version": str(latest["version"]), "to_version": str(latest["previous_version"])},
        recovery,
        reason=f"{top.service} {latest['version']} is the diagnosed regression",
    )


class Probe(Protocol):
    async def firing(self, expr: str) -> bool: ...


@dataclass(frozen=True)
class Remediation:
    deployer: Deployer
    probe: Probe
    environment: Environment
    settle_s: float = 60.0  # after the change, before the first check
    checks: int = 3  # recovered only if the alert's condition is false at every one
    interval_s: float = 20.0
    approval_ttl: timedelta = ledger.APPROVAL_TTL
    # Whose runbooks decide what may run; runs carry no tenant until M9
    tenant_id: str = "default"
    # By action type; None means just the rollback, through `deployer`
    actuators: Mapping[str, Actuator] | None = None

    def actuator_by_type(self) -> Mapping[str, Actuator]:
        if self.actuators is not None:
            return self.actuators
        return {"rollback_deploy": Rollback(self.deployer)}


def _end(status: Terminal, diagnosis: Diagnosis, reason: str | None = None) -> Outcome:
    outcome = Outcome(status=status, diagnosis=diagnosis.model_dump(mode="json"))
    if reason is not None:
        outcome["terminal_reason"] = reason
    return outcome


async def remediate(
    engine: Engine,
    run: Run,
    diagnosis: Diagnosis,
    deploys: Sequence[Mapping[str, Any]],
    config: Remediation,
    events: RunEvents,
) -> Outcome:
    """Plan, decide, wait for a person if needed, act once, then check recovery."""
    entries = ledger.actions(engine, run.id)
    if not entries:
        proposed = plan(diagnosis, deploys, run.alert)
        if isinstance(proposed, NoSafeAction):
            events.add("remediation.none", payload={"reason": proposed.reason})
            return _end("completed", diagnosis)
        ledger.propose(engine, run.id, proposed)
        payload = proposed.model_dump(mode="json")
        events.add("remediation.proposed", task=proposed.id, payload=payload)
        entries = ledger.actions(engine, run.id)
    entry = entries[0]
    action = entry.action
    actuators = config.actuator_by_type()

    if entry.status == "proposed" and ledger.latest_approval_id(engine, run.id) is None:
        with engine.connect() as conn:
            catalogue = runbooks.catalogue(conn, config.tenant_id)
        decision = policy.decide(
            action_type=action.action_type,
            target_service=action.target_service,
            environment=config.environment,
            diagnosis_status=diagnosis.status,
            known_services=config.deployer.services(),
            executed_this_run=0,
            catalogue=catalogue,
            actuators=actuators.keys(),
        )
        verdict = {"verdict": decision.verdict, "reasons": list(decision.reasons)}
        events.add("policy.decided", task=action.id, payload=verdict)
        if decision.verdict == "forbidden":
            ledger.reject(engine, run.id, action.id)
            why = "; ".join(decision.reasons)
            return _end("escalated", diagnosis, f"remediation forbidden: {why}")
        if decision.verdict == "auto":
            ledger.approve_automatically(engine, run.id, action.id)
        else:
            approval = ledger.request_approval(engine, run.id, action.id, ttl=config.approval_ttl)
            expires = ledger.expiry(engine, approval).isoformat()
            asked = {"approval_id": approval, "expires_at": expires}
            events.add("approval.requested", task=action.id, payload=asked)
        entry = ledger.actions(engine, run.id)[0]

    if entry.status == "proposed":  # a person has been asked
        approval = ledger.latest_approval_id(engine, run.id)
        if approval is None:
            raise RuntimeError(f"{action.id} is proposed with no approval requested")
        status = ledger.approval_status(engine, approval)
        if status == "expired":
            ledger.reject(engine, run.id, action.id)
            return _end("escalated", diagnosis, "the approval expired before anyone decided")
        if status == "pending":
            return Outcome(
                status="waiting_approval",
                diagnosis=diagnosis.model_dump(mode="json"),
                wake_at=ledger.expiry(engine, approval),
            )
        entry = ledger.actions(engine, run.id)[0]
    if entry.status == "rejected":
        return _end("escalated", diagnosis, "the fix was rejected; a person takes it from here")

    if entry.status in ("approved", "executing"):
        actuator = actuators.get(action.action_type)
        if actuator is None:  # approved, but this worker was started without a way to do it
            why = f"approved, but nothing here can carry out {action.action_type}"
            return _end("escalated", diagnosis, why)
        events.add("action.executing", task=action.id, payload=dict(action.params))
        entry = ledger.execute(engine, run.id, action.id, actuator)
        if entry.reconciled is not None:
            events.add("action.reconciled", task=action.id, payload=entry.reconciled.payload())
        kind = "action.succeeded" if entry.status == "succeeded" else "action.failed"
        events.add(kind, task=action.id, payload={"error": entry.error} if entry.error else {})
    if entry.status == "failed":
        return _end("escalated", diagnosis, f"the {action.action_type} failed: {entry.error}")

    # Every check is due at a fixed time after the change landed. Until it is, the run parks
    # rather than holding a worker, and each check taken is recorded once, so a resumed run
    # takes the next one and repeats none
    landed = ledger.finished_at(engine, run.id, action.id)
    if landed is None:
        raise RuntimeError(f"{action.id} succeeded with no finish time")
    sampled = {
        int(e.payload["check"]): bool(e.payload["firing"])
        for e in events.read()
        if e.kind == "recovery.sampled" and e.payload.get("action") == action.id
    }
    for check in range(len(sampled), config.checks):
        due = landed + timedelta(seconds=config.settle_s + check * config.interval_s)
        if ledger.database_now(engine) < due:
            return Outcome(
                status="waiting_timer", diagnosis=diagnosis.model_dump(mode="json"), wake_at=due
            )
        firing = await config.probe.firing(action.recovery_query)
        sample = {"action": action.id, "check": check, "firing": firing}
        events.add("recovery.sampled", task=f"{action.id}#{check}", payload=sample)
        sampled[check] = firing
    firing = any(sampled.values())
    events.add("recovery.checked", task=action.id, payload={"recovered": not firing})
    if firing:
        why = f"the service did not recover after {action.action_type} on {action.target_service}"
        return _end("escalated", diagnosis, why)
    return _end("completed", diagnosis)
