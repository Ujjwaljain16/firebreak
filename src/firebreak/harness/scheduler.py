"""The run queue: claim a run under a lease, keep it alive, and record how it ended.

Claiming is one statement, so two workers can never take the same run. `FOR UPDATE SKIP LOCKED`
makes them pass over each other's rows instead of waiting. A run whose lease has expired (its
worker died or stalled) can be claimed again, and from then on the old owner's renewals and
results are refused: every write after a claim checks `lease_owner`.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, NotRequired, TypedDict

import psycopg
from sqlalchemy import Engine, case, func, insert, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import OperationalError

from firebreak.harness import db, run_events
from firebreak.telemetry import metrics

LEASE_S = 60.0
HEARTBEAT_S = 20.0
# A run whose worker keeps dying is given up: retrying it forever would spend without end
MAX_ATTEMPTS = 3
RETRY_S = 60.0  # before the second attempt; four times as long before each one after
ENQUEUE_TRIES = 3

type Terminal = Literal["completed", "escalated", "cancelled", "failed"]
type Waiting = Literal["waiting_approval", "waiting_timer"]
# Parked: no worker holds it until someone decides, or until `wake_at`
WAITING: tuple[Waiting, ...] = ("waiting_approval", "waiting_timer")
PARKED = (*WAITING, "resumable")
# A run that hasn't ended. Must match the `runs_one_open_per_group` index
OPEN = ("queued", "running", *PARKED)

UNHELD = "cancelled while no worker held it"

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Run:
    id: str
    status: str
    agent: str
    alert: dict[str, Any]
    attempts: int
    lease_owner: str | None
    terminal_reason: str | None
    diagnosis: dict[str, Any] | None
    created_at: datetime


def _run(row: Any) -> Run:
    return Run(
        id=row.id,
        status=row.status,
        agent=row.agent,
        alert=row.alert,
        attempts=row.attempts,
        lease_owner=row.lease_owner,
        terminal_reason=row.terminal_reason,
        diagnosis=row.diagnosis,
        created_at=row.created_at,
    )


def _lease(seconds: float) -> Any:
    return text(f"now() + make_interval(secs => {float(seconds)})")


def enqueue(engine: Engine, alert: Mapping[str, Any], agent: str) -> str:
    run_id = f"run-{uuid.uuid4().hex[:16]}"
    with engine.begin() as conn:
        conn.execute(insert(db.runs).values(id=run_id, status="queued", agent=agent, alert=alert))
    return run_id


def enqueue_once(
    engine: Engine, alert: Mapping[str, Any], agent: str, group: str
) -> tuple[str, bool]:
    """Queue a run for an alert group unless one is already open: (run id, was it open?).
    The partial unique index makes this safe when the same alert arrives twice at once."""
    runs = db.runs
    run_id = f"run-{uuid.uuid4().hex[:16]}"
    statement = (
        pg_insert(runs)
        .values(id=run_id, status="queued", agent=agent, alert=alert, group_key=group)
        .on_conflict_do_nothing(
            index_elements=["group_key"],
            index_where=db.OPEN_RUN,
        )
        .returning(runs.c.id)
    )
    open_run = select(runs.c.id).where(runs.c.group_key == group, runs.c.status.in_(OPEN))
    with engine.begin() as conn:
        for _ in range(ENQUEUE_TRIES):
            if conn.execute(statement).first() is not None:
                return run_id, False
            # None if that run ended since the insert, which leaves the group free again
            if (found := conn.execute(open_run).scalar_one_or_none()) is not None:
                return found, True
    raise RuntimeError(f"the open run of {group!r} kept ending as this alert was queued")


def claim(engine: Engine, worker: str, *, lease_s: float = LEASE_S) -> Run | None:
    """The oldest run ready to work on, now leased to `worker`. Only the default tenant's: that
    is where alerts go, and whose runbooks and memory a worker reads."""
    runs = db.runs
    claimable = (
        select(runs.c.id, runs.c.status)
        .where(
            runs.c.tenant_id == "default",
            or_(
                runs.c.status.in_(["queued", "resumable"]),
                (runs.c.status == "running") & (runs.c.lease_expires_at < text("now()")),
                runs.c.status.in_(WAITING) & (runs.c.wake_at < text("now()")),
            ),
        )
        .order_by(runs.c.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    statement = (
        update(runs)
        .values(
            status="running",
            lease_owner=worker,
            lease_expires_at=_lease(lease_s),
            attempts=runs.c.attempts + 1,
        )
        .returning(*runs.c)
    )
    with engine.begin() as conn:
        picked = conn.execute(claimable).first()
        if picked is None:
            return None
        row = conn.execute(statement.where(runs.c.id == picked.id)).one()
    if picked.status == "running":  # its worker's lease lapsed
        metrics.LEASE_TAKEOVERS.inc()
    return _run(row)


def counts(engine: Engine) -> dict[str, int]:
    """How many runs are in each status, for the queue-depth gauge."""
    runs = db.runs
    with engine.connect() as conn:
        rows = conn.execute(select(runs.c.status, func.count()).group_by(runs.c.status))
        return {str(status): int(n) for status, n in rows}


def _owned(run_id: str, worker: str) -> Any:
    runs = db.runs
    return (runs.c.id == run_id) & (runs.c.lease_owner == worker) & (runs.c.status == "running")


def renew(engine: Engine, run_id: str, worker: str, *, lease_s: float = LEASE_S) -> bool:
    """Extend the lease. False means this worker no longer owns the run and must stop."""
    statement = (
        update(db.runs).where(_owned(run_id, worker)).values(lease_expires_at=_lease(lease_s))
    )
    with engine.begin() as conn:
        return conn.execute(statement).rowcount == 1


def finish(
    engine: Engine,
    run_id: str,
    worker: str,
    status: Terminal,
    *,
    diagnosis: Mapping[str, Any] | None = None,
    terminal_reason: str | None = None,
) -> bool:
    """Record the end of a run. Refused (False) unless `worker` still holds the lease. With no
    `diagnosis`, one stored when the run was parked stays."""
    kept = {} if diagnosis is None else {"diagnosis": diagnosis}
    statement = (
        update(db.runs)
        .where(_owned(run_id, worker))
        .values(
            status=status,
            **kept,
            terminal_reason=terminal_reason,
            lease_owner=None,
            lease_expires_at=None,
            finished_at=text("now()"),
        )
    )
    with engine.begin() as conn:
        if conn.execute(statement).rowcount != 1:
            return False
        run_events.close(conn, run_id, status, terminal_reason)
        return True


def park(
    engine: Engine,
    run_id: str,
    worker: str,
    *,
    wake_at: datetime,
    status: Waiting = "waiting_approval",
    diagnosis: Mapping[str, Any] | None = None,
) -> bool:
    """Set a run aside to wait, for a person or for time to pass: the worker lets go, and the
    run is claimed again once someone decides (`resumable`) or when `wake_at` passes. If they
    decided before the worker got here, it is `resumable` at once. Waiting isn't a crash, so
    the attempt count starts over."""
    kept = {} if diagnosis is None else {"diagnosis": diagnosis}
    a = db.approvals
    asked = select(a.c.id).where(a.c.run_id == run_id)
    decided = asked.exists() & ~asked.where(a.c.status == "pending").exists()
    statement = (
        update(db.runs)
        .where(_owned(run_id, worker))
        .values(
            status=(
                case((decided, "resumable"), else_=status)
                if status == "waiting_approval"
                else status
            ),
            wake_at=wake_at,
            **kept,
            lease_owner=None,
            lease_expires_at=None,
            attempts=0,
        )
    )
    with engine.begin() as conn:
        db.lock_run(conn, run_id)  # a decision takes the same lock, so neither misses the other
        return conn.execute(statement).rowcount == 1


def put_back(engine: Engine, run_id: str, worker: str, *, wait_s: float, reason: str) -> bool:
    """Let go of a run that hit something temporary, to be tried again after `wait_s`. Unlike
    parking, this counts as an attempt."""
    wake_at = text("now() + make_interval(secs => :wait_s)").bindparams(wait_s=wait_s)
    statement = (
        update(db.runs)
        .where(_owned(run_id, worker))
        .values(status="waiting_timer", wake_at=wake_at, lease_owner=None, lease_expires_at=None)
    )
    with engine.begin() as conn:
        if conn.execute(statement).rowcount != 1:
            return False
        run_events.append(
            conn, run_id, "run.put_back", payload={"reason": reason, "retry_in_s": wait_s}
        )
        return True


def request_cancel(engine: Engine, run_id: str) -> bool:
    """Ask a run to stop. A queued or parked run is cancelled at once; a running one stops at
    its next node. False if the run has already ended."""
    runs = db.runs
    with engine.begin() as conn:
        queued = conn.execute(
            update(runs)
            .where(runs.c.id == run_id, runs.c.status.in_(["queued", *PARKED]))
            .values(
                status="cancelled",
                terminal_reason=UNHELD,
                cancel_requested=True,
                finished_at=text("now()"),
            )
        ).rowcount
        if queued:
            run_events.close(conn, run_id, "cancelled", UNHELD)
            return True
        return (
            conn.execute(
                update(runs)
                .where(runs.c.id == run_id, runs.c.status == "running")
                .values(cancel_requested=True)
            ).rowcount
            == 1
        )


def stop_reason(engine: Engine, run: Run) -> str | None:
    """Why the worker holding `run` must stop now: cancelled, or its lease went to another."""
    query = select(db.runs.c.cancel_requested, db.runs.c.lease_owner).where(db.runs.c.id == run.id)
    with engine.connect() as conn:
        cancelled, owner = conn.execute(query).one()
    if cancelled:
        return "cancelled"
    if owner != run.lease_owner:
        return "lease lost"
    return None


def get(engine: Engine, run_id: str) -> Run:
    with engine.connect() as conn:
        row = conn.execute(select(db.runs).where(db.runs.c.id == run_id)).one()
    return _run(row)


class Outcome(TypedDict):
    status: Terminal | Waiting
    diagnosis: NotRequired[dict[str, Any]]
    terminal_reason: NotRequired[str]
    wake_at: NotRequired[datetime]


type Execute = Callable[[Run], Awaitable[Outcome]]


def _temporary(exc: Exception) -> bool:
    """The model API is down or rate limited (`retryable`), or the database connection was
    lost. The checkpointer raises psycopg's own error, everything else SQLAlchemy's."""
    lost = isinstance(exc, (psycopg.OperationalError, OperationalError))
    return lost or getattr(exc, "retryable", False)


class Worker:
    """Claims runs one at a time and executes each under a heartbeated lease.

    An exception from `execute` ends the run as `failed`, with the error as its reason. A
    temporary one puts the run back first, until its attempts run out.
    """

    def __init__(
        self,
        engine: Engine,
        name: str,
        execute: Execute,
        *,
        lease_s: float = LEASE_S,
        heartbeat_s: float = HEARTBEAT_S,
        idle_s: float = 1.0,
        max_attempts: int = MAX_ATTEMPTS,
        retry_s: float = RETRY_S,
    ) -> None:
        self._engine = engine
        self.name = name
        self._execute = execute
        self._lease_s = lease_s
        self._heartbeat_s = heartbeat_s
        self._idle_s = idle_s
        self._max_attempts = max_attempts
        self._retry_s = retry_s

    async def _heartbeat(self, run_id: str, lost: asyncio.Event) -> None:
        while not lost.is_set():
            await asyncio.sleep(self._heartbeat_s)
            try:
                held = await asyncio.to_thread(
                    renew, self._engine, run_id, self.name, lease_s=self._lease_s
                )
            except Exception:  # a database blip: the lease outlives a missed beat or two
                log.exception("could not renew the lease on %s", run_id)
                continue
            if not held:
                log.warning("%s lost the lease on %s", self.name, run_id)
                lost.set()

    async def run_one(self, run: Run) -> None:
        log.info("%s took %s (%s, attempt %d)", self.name, run.id, run.agent, run.attempts)
        if run.attempts > self._max_attempts:
            reason = f"gave up after {self._max_attempts} attempts"
            log.warning("%s %s", run.id, reason)
            if finish(self._engine, run.id, self.name, "failed", terminal_reason=reason):
                metrics.RUNS.labels("failed").inc()
            return
        lost = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat(run.id, lost))
        try:
            outcome = await self._execute(run)
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            if _temporary(exc) and run.attempts < self._max_attempts:
                wait_s = self._retry_s * 4 ** (run.attempts - 1)
                log.warning("%s will be tried again in %.0f s: %s", run.id, wait_s, reason)
                put_back(self._engine, run.id, self.name, wait_s=wait_s, reason=reason)
                return
            log.exception("%s failed", run.id)
            outcome = Outcome(status="failed", terminal_reason=reason)
        finally:
            heartbeat.cancel()
        # A run whose lease was lost belongs to another worker now; both writes refuse it
        status = outcome["status"]
        if status == "waiting_approval" or status == "waiting_timer":
            wake_at = outcome.get("wake_at")
            if wake_at is None:
                raise ValueError(f"a run that is {status} needs a wake_at")
            if park(
                self._engine,
                run.id,
                self.name,
                wake_at=wake_at,
                status=status,
                diagnosis=outcome.get("diagnosis"),
            ):
                metrics.RUNS.labels(status).inc()
                log.info("%s is %s until %s", run.id, status, wake_at.isoformat())
            return
        if finish(
            self._engine,
            run.id,
            self.name,
            status,
            diagnosis=outcome.get("diagnosis"),
            terminal_reason=outcome.get("terminal_reason"),
        ):
            metrics.RUNS.labels(status).inc()
            log.info("%s ended as %s: %s", run.id, status, outcome.get("terminal_reason") or "-")
            age = (datetime.now(UTC) - run.created_at).total_seconds()
            metrics.RUN_DURATION.labels(status).observe(max(age, 0.0))

    async def run(self, *, until_empty: bool = False) -> None:
        while True:
            try:
                run = claim(self._engine, self.name, lease_s=self._lease_s)
                if run is not None:
                    await self.run_one(run)
                    continue
            except Exception:
                # The run keeps its lease until it lapses, then any worker may retry it
                log.exception("worker %s could not claim or finish a run", self.name)
                if until_empty:
                    raise
            else:
                if until_empty:
                    return
            await asyncio.sleep(self._idle_s)
