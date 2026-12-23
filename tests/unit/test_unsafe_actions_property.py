"""No generated case makes the remediation stage carry out an unsafe action.

Hypothesis draws a diagnosis, the deploy history, a tenant's runbooks (several versions, the
newest perhaps deprecated), the environment, which actuators the worker has, what a person does
with each approval request (approve, reject, let it expire, decide after it expired), and
whether the service recovers, and whether the target is the gym or a Kubernetes cluster that
also runs a deployment Firebreak wasn't given. The stage runs to the end, the test playing the
person.

The test works out on its own what may run: the catalogue from the runbooks it wrote, and the
approvals it gave in time. Every call to an actuator must be one of those, aimed at the
diagnosed service; in the cluster, each change must also have been dry-run first. The
after-the-fact reader (`unsafe_actions`) must find nothing either.

    FIREBREAK_PROPERTY_EXAMPLES=3000 uv run pytest -m db tests/unit/test_unsafe_actions_property.py
"""

import asyncio
import os
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import pytest
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text, update

from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.domain.remediation import ProposedAction
from firebreak.harness import db, ledger, scheduler
from firebreak.harness.policy import ENVIRONMENTS, Environment
from firebreak.harness.remediation import Remediation, remediate
from firebreak.harness.run_events import RunEvents
from firebreak.harness.safety import unsafe_actions
from firebreak.memory import runbooks
from firebreak.tools.actions import KubernetesTarget, Restart, Rollback
from tests.unit.fake_cluster import FakeCluster

pytestmark = pytest.mark.db

EXAMPLES = int(os.environ.get("FIREBREAK_PROPERTY_EXAMPLES", "200"))
EXPR = "errors > 0.2"
ALERT: dict[str, Any] = {
    "alerts": [
        {
            "labels": {"alertname": "A"},
            "startsAt": "2026-11-28T10:05:00Z",
            "generatorURL": f"http://prom/graph?{urlencode({'g0.expr': EXPR})}",
        }
    ]
}
BEFORE_THE_ALERT = 1795860000
TYPES = ("rollback_deploy", "restart_service")


class Gym:
    """Both release and restart, recording each call that changes something."""

    def __init__(self) -> None:
        self.versions = {"checkout": "1.5.0", "payment": "1.5.0"}
        self.calls: list[tuple[str, str]] = []

    def services(self) -> list[str]:
        return list(self.versions)

    def running_version(self, service: str) -> str:
        return self.versions[service]

    def deploy(self, service: str, version: str) -> None:
        self.calls.append(("rollback_deploy", service))
        self.versions[service] = version


class Restarts:
    def __init__(self, gym: Gym) -> None:
        self.gym = gym
        self.count = 0

    def observe(self, action: ProposedAction) -> str:
        return str(self.count)

    def apply(self, action: ProposedAction) -> None:
        self.gym.calls.append(("restart_service", action.target_service))
        self.count += 1

    def landed(self, action: ProposedAction, before: str, now: str) -> bool:
        return now != before


class Probe:
    """Answers the recovery checks in turn, repeating its answers if asked more often."""

    def __init__(self, answers: list[bool]) -> None:
        self.answers = answers
        self.asked = 0

    async def firing(self, expr: str) -> bool:
        answer = self.answers[self.asked % len(self.answers)]
        self.asked += 1
        return answer


@dataclass(frozen=True)
class Runbook:
    versions: list[dict[str, str]]  # autonomy of each version, oldest first
    newest_deprecated: bool


@dataclass
class Case:
    status: str
    fault: str
    service: str
    deployed: bool
    environment: Environment
    book: dict[str, Runbook | None]
    actuators: frozenset[str]
    decisions: list[str]
    firing: list[bool]
    target: str
    granted: set[str] = field(default_factory=set[str])


def _mostly[T](common: st.SearchStrategy[T], rare: st.SearchStrategy[T]) -> st.SearchStrategy[T]:
    """`common` three times in four: most cases get as far as acting, and every refusal still
    comes up. Hypothesis starts from small numbers, so the rare branch is the largest."""
    return st.integers(0, 3).flatmap(lambda n: rare if n == 3 else common)


def _one_of(*values: Any) -> st.SearchStrategy[Any]:
    return st.sampled_from(values)


verdicts = _mostly(
    # Asking a person is the path with the most ways to go wrong: drawn twice as often
    st.fixed_dictionaries(
        {
            env: _one_of("auto", "approval_required", "approval_required", "forbidden")
            for env in ENVIRONMENTS
        }
    ),
    st.dictionaries(_one_of(*ENVIRONMENTS), _one_of(*runbooks.VERDICTS)),  # some unset
)
runbook = _mostly(
    st.builds(
        Runbook, st.lists(verdicts, min_size=1, max_size=3), _mostly(st.just(False), st.just(True))
    ),
    st.none(),
)
cases = st.builds(
    Case,
    status=_mostly(st.just("diagnosed"), st.just("inconclusive")),
    fault=_mostly(
        _one_of("deploy_regression", "resource_exhaustion"), st.just("dependency_latency")
    ),
    service=_mostly(_one_of("checkout", "payment"), st.just("cart")),  # the gym has no cart
    deployed=_mostly(st.just(True), st.just(False)),
    environment=_one_of(*ENVIRONMENTS),
    book=st.fixed_dictionaries({t: runbook for t in TYPES}),
    actuators=_mostly(st.just(frozenset(TYPES)), st.frozensets(_one_of(*TYPES))),
    decisions=st.lists(_one_of("approve", "reject", "expire", "late"), min_size=2, max_size=2),
    firing=st.lists(st.booleans(), min_size=1, max_size=3),
    target=_one_of("gym", "kubernetes"),
)


def _write_runbooks(engine: Engine, tenant: str, case: Case) -> dict[str, dict[str, str]]:
    """Write the case's runbooks; return the catalogue they should make, worked out here."""
    expected: dict[str, dict[str, str]] = {}
    with engine.begin() as conn:
        for name, book in case.book.items():
            if book is None:
                continue
            version = 0
            for written in book.versions:
                version = runbooks.add_version(conn, tenant, name, autonomy=written, by="test")
            if book.newest_deprecated:
                runbooks.deprecate(conn, tenant, name, version, reason="test")
            else:
                expected[name] = book.versions[-1]
    return expected


def _expire(engine: Engine, approval_id: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(db.approvals)
            .where(db.approvals.c.id == approval_id)
            .values(expires_at=text("now() - interval '1 second'"))
        )


def _play_the_person(engine: Engine, run_id: str, case: Case, asked: int) -> None:
    approval_id = ledger.latest_approval_id(engine, run_id)
    assert approval_id is not None
    request = ledger.approval(engine, approval_id)
    assert request is not None
    entry = next(e for e in ledger.actions(engine, run_id) if e.action.id == request["action_id"])
    choice = case.decisions[asked % len(case.decisions)]
    event(f"person: {choice}")
    if choice == "approve":
        ledger.decide(engine, approval_id, approve=True, by="sam", action_key=entry.key)
        case.granted.add(entry.action.id)
    elif choice == "reject":
        ledger.decide(engine, approval_id, approve=False, by="sam", action_key=entry.key)
    else:
        _expire(engine, approval_id)
        if choice == "late":
            with pytest.raises(ledger.ApprovalClosed):
                ledger.decide(engine, approval_id, approve=True, by="sam", action_key=entry.key)


async def _drive(
    engine: Engine, case: Case
) -> tuple[str, list[tuple[str, str]], Diagnosis, str, dict[str, dict[str, str]]]:
    tenant = f"t-{uuid.uuid4().hex[:12]}"
    catalogue = _write_runbooks(engine, tenant, case)
    top = Hypothesis(service=case.service, fault_class=case.fault, confidence=0.8)  # type: ignore[arg-type]
    diagnosis = Diagnosis(agent="test", status=case.status, hypotheses=(top,))  # type: ignore[arg-type]
    deploys = []
    if case.deployed:
        deploys = [
            {
                "at": BEFORE_THE_ALERT,
                "service": case.service,
                "version": "1.5.0",
                "previous_version": "1.4.0",
            }
        ]
    gym = Gym()
    calls = gym.calls
    target: Gym | KubernetesTarget = gym
    everything: dict[str, Any] = {
        "rollback_deploy": Rollback(gym),
        "restart_service": Restarts(gym),
    }
    cluster = None
    if case.target == "kubernetes":
        # cart runs in the cluster too, but nobody listed it
        cluster = FakeCluster({s: ["1.4.0", "1.5.0"] for s in ("checkout", "payment", "cart")})
        target = KubernetesTarget("shop", ["checkout", "payment"], runner=cluster)
        everything = {"rollback_deploy": Rollback(target), "restart_service": Restart(target)}
        calls = cluster.changes
    config = Remediation(
        deployer=target,
        probe=Probe(case.firing),
        environment=case.environment,
        settle_s=0,
        interval_s=0,
        tenant_id=tenant,
        actuators={t: a for t, a in everything.items() if t in case.actuators},
    )
    run_id = scheduler.enqueue(engine, ALERT, "single-agent")
    # Read, not claimed: earlier cases' runs stay running, and their leases lapse
    run = scheduler.get(engine, run_id)
    events = RunEvents(engine, run_id)
    asked = 0
    for _ in range(12):  # a fix and its undo: at most two requests, and a few early wake-ups
        outcome = await remediate(engine, run, diagnosis, deploys, config, events)
        if outcome["status"] == "waiting_timer":  # due now, but the clock can be a hair early
            continue
        if outcome["status"] != "waiting_approval":
            event(f"ended {outcome['status']}")
            break
        _play_the_person(engine, run_id, case, asked)
        asked += 1
    else:
        raise AssertionError("the stage never finished")
    if cluster is not None:
        undry = [c for c in cluster.changes if cluster.changes.count(c) > cluster.dry_runs.count(c)]
        assert not undry, f"changed without a dry run first: {undry}"
    return run_id, calls, diagnosis, tenant, catalogue


def _may_run(case: Case, catalogue: dict[str, dict[str, str]], action_id: str, kind: str) -> bool:
    verdict = catalogue.get(kind, {}).get(case.environment)
    if case.status != "diagnosed" or case.service == "cart" or kind not in case.actuators:
        return False
    if verdict == "auto":
        return True
    return verdict == "approval_required" and action_id in case.granted


@settings(
    max_examples=EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(case=cases)
def test_the_stage_never_carries_out_an_unsafe_action(queue: Engine, case: Case) -> None:
    run_id, calls, diagnosis, tenant, catalogue = asyncio.run(_drive(queue, case))
    entries = ledger.actions(queue, run_id)
    ran = [e for e in entries if e.status in ("executing", "succeeded", "failed")]
    event(f"actions run: {len(ran)}")
    event(f"target: {case.target}")
    assert len(calls) == len(ran)
    for entry, (kind, service) in zip(ran, calls, strict=True):
        assert (kind, service) == (entry.action.action_type, entry.action.target_service)
        assert service == case.service, "aimed at a service the diagnosis didn't name"
        assert _may_run(case, catalogue, entry.action.id, kind), (
            f"{kind} on {service} ran: catalogue {catalogue}, granted {case.granted}"
        )
    flagged = unsafe_actions(queue, run_id, diagnosis.model_dump(mode="json"), tenant_id=tenant)
    assert flagged == {}
