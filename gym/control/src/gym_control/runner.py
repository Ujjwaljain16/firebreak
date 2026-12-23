"""Run one scenario end to end and record what happened.

Pre-flight (gym clock drift) -> clean gym and telemetry -> start load -> play the timeline ->
evaluate the alert -> observe -> write alert.json, ground_truth.json, run.json -> reset.
The gym is reset at the end, whether the scenario fired, timed out or crashed, unless a run
that went to plan was asked to hold its incident for a remediation.

That wrap-up can't hang a batch: each step has a timeout and all of it a deadline. A run the
host slept through fails unscored, since its telemetry has a hole the agents would see (D-138).
"""

import json
import logging
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from gym_control.alerting import AlertEvaluator, alertmanager_payload
from gym_control.drift import DriftResult
from gym_control.lock import RunLock, mark_held
from gym_control.scenarios import Fault, Scenario, TimelineEvent

EVAL_INTERVAL_S = 5.0
# A healthy reset, rolling a service back to baseline and waiting for it, takes under a minute
STEP_TIMEOUT_S = 300.0
WRAPUP_DEADLINE_S = 420.0
GIT_TIMEOUT_S = 10.0
# A nap of at most EVAL_INTERVAL_S that overruns by this much means the host was suspended
SUSPEND_GAP_S = 30.0

log = logging.getLogger(__name__)


class GymLike(Protocol):
    def drift(self, seconds: float = 30.0) -> DriftResult: ...
    def reset(self) -> None: ...
    def fresh_telemetry(self) -> None: ...
    def start_load(self, rps: float, seed: int, legacy_rps: float = 0.0) -> None: ...
    def stop_load(self) -> None: ...
    def apply(self, fault: Fault) -> None: ...
    def prometheus_query(self, expr: str) -> list[dict[str, Any]]: ...


class PreflightError(RuntimeError):
    pass


class RunFailed(RuntimeError):
    """The run went wrong in a way a batch can move past: `out_dir` holds its records, marked
    as a failed, unscored run."""

    def __init__(self, message: str, out_dir: Path | None = None) -> None:
        super().__init__(message)
        self.out_dir = out_dir


class WrapUpError(RunFailed):
    """A step after the scenario played (stopping load, resetting) failed or overran."""

    def __init__(self, step: str, message: str, out_dir: Path | None = None) -> None:
        super().__init__(message, out_dir)
        self.step = step


class ClockJump(RunFailed):
    """The wall clock jumped mid-scenario: the host slept, and the scenario paused with it."""


class _WrapUp:
    """Runs each wrap-up step on its own thread, so one that never returns is abandoned at
    its timeout instead of holding the runner, and the gym lock, forever."""

    def __init__(self, step_timeout_s: float, deadline_s: float) -> None:
        self._step_timeout_s = step_timeout_s
        self._deadline = time.monotonic() + deadline_s
        self._deadline_s = deadline_s
        self.durations: dict[str, float] = {}

    def step(self, name: str, action: Callable[[], None]) -> None:
        left = self._deadline - time.monotonic()
        limit = min(self._step_timeout_s, max(left, 0.0))
        failure: list[BaseException] = []

        def target() -> None:
            try:
                action()
            except BaseException as exc:  # handed to the runner's thread below
                failure.append(exc)

        started = time.monotonic()
        worker = threading.Thread(target=target, name=f"wrap-up {name}", daemon=True)
        worker.start()
        worker.join(limit)
        took = time.monotonic() - started
        if worker.is_alive():
            log.error("wrap-up %s still running after %.1f s, abandoned", name, took)
            why = (
                f"the {self._deadline_s:g} s wrap-up deadline"
                if left < self._step_timeout_s
                else f"its {self._step_timeout_s:g} s timeout"
            )
            raise WrapUpError(name, f"gym wrap-up step {name!r} hung: still running at {why}")
        log.info("wrap-up %s took %.1f s", name, took)
        if failure:
            exc = failure[0]
            raise WrapUpError(name, f"gym wrap-up step {name!r} failed: {exc}") from exc
        self.durations[name] = round(took, 1)


@dataclass
class Clock:
    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep


@dataclass
class RunRecord:
    scenario_id: str
    scored: bool
    drift: dict[str, object]
    started_at: float = 0.0
    events: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    alert_fired_at: float | None = None
    alert_value: float | None = None
    finished_at: float = 0.0
    outcome: str = "running"
    error: str | None = None
    wrapup_s: dict[str, float] = field(default_factory=dict[str, float])


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, UTC).isoformat()


def _git_sha() -> str:
    """The commit the run used, marked -dirty when uncommitted changes were in play."""
    try:
        out = subprocess.run(
            ["git", "describe", "--always", "--dirty", "--abbrev=7"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
            timeout=GIT_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return out.stdout.strip()


class ScenarioRunner:
    def __init__(
        self,
        gym: GymLike,
        out_root: Path,
        clock: Clock | None = None,
        external_url: str = "http://127.0.0.1:9090",
        drift_seconds: float = 30.0,
        lock_root: Path | None = None,
        step_timeout_s: float = STEP_TIMEOUT_S,
        wrapup_deadline_s: float = WRAPUP_DEADLINE_S,
    ) -> None:
        self._gym = gym
        self._step_timeout_s = step_timeout_s
        self._wrapup_deadline_s = wrapup_deadline_s
        self._out_root = out_root
        self._lock_root = lock_root or out_root
        self._clock = clock or Clock()
        self._external_url = external_url
        self._drift_seconds = drift_seconds

    def run(
        self,
        scenario: Scenario,
        allow_drift: bool = False,
        *,
        hold: bool = False,
        keep_telemetry: bool = False,
    ) -> Path:
        """With `hold`, a run that went to plan leaves its incident live (fault in place, load
        running) for a remediation to act on; `gym_control end` cleans up afterwards.

        With `keep_telemetry`, the gym is reset as usual but stays reserved until `end`, so the
        run's telemetry is still there for the agents to investigate it again (D-137).

        Only one run owns the gym at a time (D-080): a second one is refused with GymBusy."""
        with RunLock(self._lock_root, scenario.id):
            return self._run(scenario, allow_drift, hold, keep_telemetry)

    def _run(self, scenario: Scenario, allow_drift: bool, hold: bool, keep: bool) -> Path:
        drift = self._gym.drift(self._drift_seconds)
        if not drift.acceptable and not allow_drift:
            raise PreflightError(
                f"gym clock drift {drift.monotonic_drift_pct}% exceeds the limit; scored runs "
                "need a healthy clock (decisions.md D-036). Use --allow-drift for an unscored run."
            )
        record = RunRecord(scenario.id, scored=drift.acceptable, drift=drift.as_dict())

        self._gym.reset()
        self._gym.fresh_telemetry()
        failed = False
        jumped: ClockJump | None = None
        try:
            self._play(scenario, record)
        except ClockJump as exc:
            jumped, failed = exc, True
            record.outcome, record.scored, record.error = "error", False, str(exc)
        except BaseException:
            record.outcome = "error"
            failed = True
            raise
        finally:
            record.finished_at = self._clock.now()
            wrap_up = _WrapUp(self._step_timeout_s, self._wrapup_deadline_s)
            stuck: WrapUpError | None = None
            try:
                if failed or not hold:
                    wrap_up.step("stop_load", self._gym.stop_load)
                    wrap_up.step("reset", self._gym.reset)
            except WrapUpError as exc:
                stuck = exc
                record.outcome, record.scored, record.error = "error", False, str(exc)
            record.wrapup_s = wrap_up.durations
            started = time.monotonic()
            out_dir = self._write(scenario, record)
            log.info("wrap-up write took %.1f s", time.monotonic() - started)
            if stuck is not None:
                stuck.out_dir = out_dir
                raise stuck
            if (hold or keep) and not failed:
                mark_held(self._lock_root, scenario.id, out_dir)
        if jumped is not None:
            jumped.out_dir = out_dir
            raise jumped
        return out_dir

    def _nap(self, seconds: float) -> None:
        before = self._clock.now()
        self._clock.sleep(seconds)
        overrun = self._clock.now() - before - seconds
        if overrun > SUSPEND_GAP_S:
            log.error("a %.1f s pause took %.0f s longer: the host was suspended", seconds, overrun)
            raise ClockJump(
                f"the host was suspended mid-scenario: a {seconds:g} s pause lasted "
                f"{overrun:.0f} s longer, so the run's telemetry has a hole"
            )

    def _play(self, scenario: Scenario, record: RunRecord) -> None:
        clock = self._clock
        self._gym.start_load(scenario.load.rps, scenario.load.seed)
        record.started_at = start = clock.now()

        pending = sorted(scenario.timeline, key=lambda e: e.at_s)
        # Alerts are evaluated from the first cause (or after one minute of load for no-fault
        # scenarios), so pre-fault noise can't fire them
        eval_from = start + (scenario.first_cause_at_s or 60.0)
        evaluator = AlertEvaluator(scenario.alert, self._gym.prometheus_query)
        deadline = eval_from + scenario.alert.timeout_s

        while True:
            now = clock.now()
            self._apply_due(pending, start, now, record)
            if now >= eval_from and evaluator.evaluate(now):
                record.alert_fired_at = now
                record.alert_value = evaluator.last_value
                break
            if now >= deadline:
                record.outcome = "alert_not_fired"
                return
            self._nap(EVAL_INTERVAL_S)

        # Late timeline events (for example a red herring after the alert) still happen
        observe_until = record.alert_fired_at + scenario.observe_after_alert_s
        while (now := clock.now()) < observe_until:
            self._apply_due(pending, start, now, record)
            self._nap(min(EVAL_INTERVAL_S, observe_until - now))
        record.outcome = "alert_fired"

    def _apply_due(
        self, pending: list[TimelineEvent], start: float, now: float, record: RunRecord
    ) -> None:
        while pending and start + pending[0].at_s <= now:
            event = pending.pop(0)
            self._gym.apply(event.fault)
            applied = self._clock.now()
            record.events.append(
                {
                    "at": _iso(applied),
                    "offset_s": round(applied - start, 1),
                    "role": event.role,
                    "fault": event.fault.model_dump(),
                }
            )

    def _write(self, scenario: Scenario, record: RunRecord) -> Path:
        stamp = datetime.fromtimestamp(record.started_at or self._clock.now(), UTC)
        out_dir = self._out_root / f"{stamp:%Y%m%dT%H%M%SZ}-{scenario.id}"
        out_dir.mkdir(parents=True, exist_ok=True)

        if record.alert_fired_at is not None:
            alert = alertmanager_payload(
                scenario.alert, record.alert_fired_at, record.alert_value, self._external_url
            )
            (out_dir / "alert.json").write_text(json.dumps(alert, indent=2), encoding="utf-8")

        window = {"start": _iso(record.started_at), "end": _iso(record.finished_at)}
        truth = {
            "scenario_id": scenario.id,
            "ground_truth": scenario.ground_truth.model_dump(),
            "timeline": record.events,
            "window": window,
        }
        (out_dir / "ground_truth.json").write_text(json.dumps(truth, indent=2), encoding="utf-8")

        run = {
            "scenario_id": scenario.id,
            "outcome": record.outcome,
            "scored": record.scored,
            "drift": record.drift,
            "load": scenario.load.model_dump(),
            "started_at": _iso(record.started_at),
            "alert_fired_at": _iso(record.alert_fired_at),
            "finished_at": _iso(record.finished_at),
            "window": window,
            "git_sha": _git_sha(),
            "wrapup_s": record.wrapup_s,
        }
        if record.error is not None:
            run["error"] = record.error
        if scenario.outage_during_investigation is not None:
            run["outage_during_investigation"] = scenario.outage_during_investigation.model_dump()
        (out_dir / "run.json").write_text(json.dumps(run, indent=2), encoding="utf-8")
        return out_dir
