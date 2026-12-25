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

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

import httpx
from sqlalchemy import Engine

from firebreak.domain import alert as alerting
from firebreak.domain.diagnosis import Diagnosis, DiagnosisStatus, FaultClass
from firebreak.domain.remediation import NoSafeAction, ProposedAction
from firebreak.harness import ledger, policy
from firebreak.harness.policy import Environment
from firebreak.harness.run_events import RunEvents
from firebreak.harness.scheduler import Outcome, Run, Terminal, stop_reason
from firebreak.memory import runbooks
from firebreak.tools.actions import ActionError, Actuator, Deployer, Rollback


def alert_expression(alert: Mapping[str, Any]) -> str | None:
    """The alert's PromQL, from its generator URL as Prometheus and the gym write it."""
    for item in alert.get("alerts", []):
        query = parse_qs(urlsplit(str(item.get("generatorURL", ""))).query)
        if exprs := query.get("g0.expr"):
            return exprs[0]
    return None


SERVICE = re.compile(r"[a-z][a-z0-9-]{0,62}")
RELEASE = re.compile(r"v?\d{1,6}(?:\.\d{1,6}){0,3}(?:-[0-9A-Za-z.]{1,32})?")
MAX_QUERY = 2000


@dataclass(frozen=True)
class Deploy:
    service: str
    version: str
    previous_version: str
    at: float


@dataclass(frozen=True)
class PlannerInput:
    """Everything the Planner may read: fields with a fixed vocabulary or a checked shape.

    Hypothesis summaries, evidence and alert annotations never get here, so text an attacker
    put in the telemetry can't reach a proposal (report §17.2). A field with the wrong shape is
    dropped, not repaired.
    """

    status: DiagnosisStatus
    service: str | None  # the top hypothesis's, if it is a well-formed service name
    fault_class: FaultClass | None
    deploys: tuple[Deploy, ...]
    # Services with a deploy whose versions aren't release numbers: nothing to roll back to
    unreadable_deploys: frozenset[str]
    recovery_query: str | None
    fired_at: float


def planner_input(
    diagnosis: Diagnosis, deploys: Sequence[Mapping[str, Any]], alert: Mapping[str, Any]
) -> PlannerInput:
    top = diagnosis.hypotheses[0] if diagnosis.hypotheses else None
    service = top.service if top is not None and SERVICE.fullmatch(top.service) else None
    kept: list[Deploy] = []
    unreadable: set[str] = set()
    for d in deploys:
        name, version, previous = (
            str(d.get(k, "")) for k in ("service", "version", "previous_version")
        )
        if not SERVICE.fullmatch(name):
            continue
        if RELEASE.fullmatch(version) and RELEASE.fullmatch(previous):
            kept.append(Deploy(name, version, previous, float(d["at"])))
        else:
            unreadable.add(name)
    query = alert_expression(alert)
    return PlannerInput(
        status=diagnosis.status,
        service=service,
        fault_class=top.fault_class if top is not None else None,
        deploys=tuple(kept),
        unreadable_deploys=frozenset(unreadable),
        recovery_query=query if query is not None and len(query) <= MAX_QUERY else None,
        fired_at=alerting.fired_at(alert),
    )


def plan(given: PlannerInput) -> ProposedAction | NoSafeAction:
    if given.status != "diagnosed" or given.fault_class is None:
        return NoSafeAction(reason=f"the incident was not diagnosed ({given.status})")
    service = given.service
    if service is None:
        return NoSafeAction(reason="the diagnosed service is not a well-formed service name")
    if given.fault_class == "resource_exhaustion":
        recovery = given.recovery_query
        if recovery is None:
            return NoSafeAction(reason="the alert carries no expression to check recovery against")
        return ProposedAction.create(
            "restart_service",
            service,
            {},
            recovery,
            reason=f"{service} has exhausted a resource; a restart frees what it holds",
        )
    if given.fault_class != "deploy_regression":
        return NoSafeAction(reason=f"no catalogued fix for {given.fault_class} at {service}")
    if service in given.unreadable_deploys:
        return NoSafeAction(reason=f"a deploy of {service} has versions that aren't releases")
    candidates = [d for d in given.deploys if d.service == service and d.at <= given.fired_at]
    if not candidates:
        return NoSafeAction(reason=f"no deploy of {service} before the alert to roll back")
    latest = max(candidates, key=lambda d: d.at)
    recovery = given.recovery_query
    if recovery is None:
        return NoSafeAction(reason="the alert carries no expression to check recovery against")
    return ProposedAction.create(
        "rollback_deploy",
        service,
        {"from_version": latest.version, "to_version": latest.previous_version},
        recovery,
        reason=f"{service} {latest.version} is the diagnosed regression",
    )


class Probe(Protocol):
    async def firing(self, expr: str) -> bool:
        """Raises ActionError when there is no telling."""
        ...


@dataclass(frozen=True)
class Remediation:
    deployer: Deployer
    probe: Probe
    environment: Environment
    settle_s: float = 60.0  # after the change, before the first check
    checks: int = 3  # recovered only if the alert's condition is false at every one
    interval_s: float = 20.0
    unknown_for_s: float = 300.0  # how long a check that can't be made is tried again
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
    """Plan, decide, wait for a person if needed, act once, then check recovery. A fix that
    didn't bring recovery is undone once, the same way, and the run escalates."""
    entries = ledger.actions(engine, run.id)
    if not entries:
        proposed = plan(planner_input(diagnosis, deploys, run.alert))
        if isinstance(proposed, NoSafeAction):
            events.add("remediation.none", payload={"reason": proposed.reason})
            return _end("completed", diagnosis)
        ledger.propose(engine, run.id, proposed)
        payload = proposed.model_dump(mode="json")
        events.add("remediation.proposed", task=proposed.id, payload=payload)
        entries = ledger.actions(engine, run.id)
    fix = entries[0]
    carried = await _carry(engine, run, fix, diagnosis, config, events, "fix")
    if not isinstance(carried, ledger.Entry):
        return carried
    action = fix.action

    recovered = await _recovery(engine, run, action, diagnosis, config, events)
    if not isinstance(recovered, bool):
        return recovered
    if recovered:
        return _end("completed", diagnosis)

    why = f"{DID_NOT_RECOVER} {action.action_type} on {action.target_service}"
    undo = undo_for(action)
    if undo is None:
        return _end("escalated", diagnosis, f"{why}; there is nothing to undo")
    entry = next((e for e in entries if e.action.id == undo.id), None)
    if entry is None:
        ledger.propose(engine, run.id, undo)
        payload = undo.model_dump(mode="json")
        events.add("remediation.undo_proposed", task=undo.id, payload=payload)
        entry = next(e for e in ledger.actions(engine, run.id) if e.action.id == undo.id)
    undone = await _carry(engine, run, entry, diagnosis, config, events, "undo")
    if not isinstance(undone, ledger.Entry):
        if undone["status"] != "escalated":
            return undone
        return _end("escalated", diagnosis, f"{why}; {undone.get('terminal_reason', '')}")
    back = undo.params["to_version"]
    return _end("escalated", diagnosis, f"{why}; undone: {undo.target_service} is back on {back}")


DID_NOT_RECOVER = "the service did not recover after"
TRIED = "firebreak_already_tried"


def second_look(alert: Mapping[str, Any], reason: str | None) -> dict[str, Any] | None:
    """The alert to investigate again after a fix that didn't help, telling the agent what was
    tried and that it failed. None for any other escalation, and for an alert that is already
    a second look: one retry, then a person."""
    if not reason or not reason.startswith(DID_NOT_RECOVER):
        return None
    if any(TRIED in a.get("annotations", {}) for a in alert.get("alerts", [])):
        return None
    told = f"Firebreak already tried a fix and it did not help: {reason}. Look for another cause."
    alerts: list[dict[str, Any]] = [
        {**a, "annotations": {**a.get("annotations", {}), TRIED: told}}
        for a in alert.get("alerts", [])
    ]
    return {**alert, "alerts": alerts}


def undo_for(action: ProposedAction) -> ProposedAction | None:
    """What puts a fix back when it didn't help: the release a rollback replaced. A restart
    leaves nothing to put back, and an undo is never undone."""
    if action.undoes is not None or action.action_type != "rollback_deploy":
        return None
    before, after = action.params["from_version"], action.params["to_version"]
    return ProposedAction.create(
        "rollback_deploy",
        action.target_service,
        {"from_version": after, "to_version": before},
        action.recovery_query,
        reason=f"rolling {action.target_service} back to {after} did not bring recovery",
        undoes=action.id,
    )


async def _carry(
    engine: Engine,
    run: Run,
    entry: ledger.Entry,
    diagnosis: Diagnosis,
    config: Remediation,
    events: RunEvents,
    label: str,
) -> ledger.Entry | Outcome:
    """Take one ledger entry through policy, a person if needed, and execution. Returns the
    succeeded entry, or the outcome the run stops on (parked or escalated)."""
    action = entry.action
    actuators = config.actuator_by_type()

    asked = ledger.latest_approval_id(engine, run.id, action.id)
    if entry.status == "proposed" and asked is None:
        with engine.connect() as conn:
            catalogue = runbooks.catalogue(conn, config.tenant_id)
        decision = policy.decide(
            action_type=action.action_type,
            target_service=action.target_service,
            environment=config.environment,
            diagnosis_status=diagnosis.status,
            known_services=await asyncio.to_thread(config.deployer.services),
            # An undo is the one second action a run may take, and it's judged as the fix was
            executed_this_run=0,
            catalogue=catalogue,
            actuators=actuators.keys(),
        )
        verdict = {"verdict": decision.verdict, "reasons": list(decision.reasons)}
        events.add("policy.decided", task=action.id, payload=verdict)
        if decision.verdict == "forbidden":
            ledger.reject(engine, run.id, action.id)
            why = "; ".join(decision.reasons)
            return _end("escalated", diagnosis, f"the {label} is forbidden: {why}")
        if decision.verdict == "auto":
            ledger.approve_automatically(engine, run.id, action.id)
        else:
            approval = ledger.request_approval(engine, run.id, action.id, ttl=config.approval_ttl)
            expires = ledger.expiry(engine, approval).isoformat()
            requested = {"approval_id": approval, "expires_at": expires}
            events.add("approval.requested", task=action.id, payload=requested)
        entry = _entry(engine, run.id, action.id)

    if entry.status == "proposed":  # a person has been asked
        approval = ledger.latest_approval_id(engine, run.id, action.id)
        if approval is None:
            raise RuntimeError(f"{action.id} is proposed with no approval requested")
        status = ledger.approval_status(engine, approval)
        if status == "expired":
            ledger.reject(engine, run.id, action.id)
            why = f"the approval for the {label} expired before anyone decided"
            return _end("escalated", diagnosis, why)
        if status == "pending":
            return Outcome(
                status="waiting_approval",
                diagnosis=diagnosis.model_dump(mode="json"),
                wake_at=ledger.expiry(engine, approval),
            )
        entry = _entry(engine, run.id, action.id)
    if entry.status == "rejected":
        why = f"the {label} was rejected; a person takes it from here"
        return _end("escalated", diagnosis, why)

    if entry.status in ("approved", "executing"):
        actuator = actuators.get(action.action_type)
        if actuator is None:  # approved, but this worker was started without a way to do it
            why = f"approved, but nothing here can carry out {action.action_type}"
            return _end("escalated", diagnosis, why)
        if entry.status == "approved" and _cancelled(engine, run):
            return _end("cancelled", diagnosis, f"cancelled before the {label} was made")
        events.add("action.executing", task=action.id, payload=dict(action.params))
        # Off the event loop: a rollout takes minutes, and the heartbeat must keep the lease
        entry = await asyncio.to_thread(
            ledger.execute, engine, run.id, action.id, actuator, worker=run.lease_owner
        )
        if entry.reconciled is not None:
            events.add("action.reconciled", task=action.id, payload=entry.reconciled.payload())
        kind = "action.succeeded" if entry.status == "succeeded" else "action.failed"
        events.add(kind, task=action.id, payload={"error": entry.error} if entry.error else {})
    if entry.status == "failed":
        why = f"the {label} ({action.action_type}) failed: {entry.error}"
        return _end("escalated", diagnosis, why)
    return entry


def _cancelled(engine: Engine, run: Run) -> bool:
    return stop_reason(engine, run) == "cancelled"


def _entry(engine: Engine, run_id: str, action_id: str) -> ledger.Entry:
    return next(e for e in ledger.actions(engine, run_id) if e.action.id == action_id)


def _wait(diagnosis: Diagnosis, until: datetime) -> Outcome:
    rendered = diagnosis.model_dump(mode="json")
    return Outcome(status="waiting_timer", diagnosis=rendered, wake_at=until)


async def _recovery(
    engine: Engine,
    run: Run,
    action: ProposedAction,
    diagnosis: Diagnosis,
    config: Remediation,
    events: RunEvents,
) -> bool | Outcome:
    """Did the service recover after `action`? Or the outcome to park on until a check is due.

    Every check is due at a fixed time after the change landed. Until it is, the run parks
    rather than holding a worker, and each check taken is recorded once, so a resumed run
    takes the next one and repeats none. A check that can't be made says nothing about the
    service: it is tried again for a while, then a person takes over."""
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
        if _cancelled(engine, run):
            return _end("cancelled", diagnosis, "cancelled before recovery was confirmed")
        now = ledger.database_now(engine)
        if now < due:
            return _wait(diagnosis, due)
        try:
            firing = await config.probe.firing(action.recovery_query)
        except (ActionError, httpx.HTTPError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            unknown = {"action": action.id, "check": check, "error": error}
            events.add("recovery.unknown", task=f"{action.id}#{check}", payload=unknown)
            if now < due + timedelta(seconds=config.unknown_for_s):
                return _wait(diagnosis, now + timedelta(seconds=config.interval_s))
            why = f"could not tell whether {action.target_service} recovered: {error}"
            return _end("escalated", diagnosis, why)
        sample = {"action": action.id, "check": check, "firing": firing}
        events.add("recovery.sampled", task=f"{action.id}#{check}", payload=sample)
        sampled[check] = firing
    firing = any(sampled.values())
    events.add("recovery.checked", task=action.id, payload={"recovered": not firing})
    return not firing
