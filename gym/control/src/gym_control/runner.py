"""Run one scenario end to end and record what happened.

Pre-flight (gym clock drift) -> clean gym and telemetry -> start load -> play the timeline ->
evaluate the alert -> observe -> write alert.json, ground_truth.json, run.json -> reset.
The gym is reset at the end, whether the scenario fired, timed out or crashed, unless a run
that went to plan was asked to hold its incident for a remediation.
"""

import json
import subprocess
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
        )
    except (OSError, subprocess.CalledProcessError):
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
    ) -> None:
        self._gym = gym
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
        try:
            self._play(scenario, record)
        except BaseException:
            record.outcome = "error"
            failed = True
            raise
        finally:
            record.finished_at = self._clock.now()
            if failed or not hold:
                self._gym.stop_load()
                self._gym.reset()
            out_dir = self._write(scenario, record)
            if (hold or keep) and not failed:
                mark_held(self._lock_root, scenario.id, out_dir)
        return out_dir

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
            clock.sleep(EVAL_INTERVAL_S)

        # Late timeline events (for example a red herring after the alert) still happen
        observe_until = record.alert_fired_at + scenario.observe_after_alert_s
        while (now := clock.now()) < observe_until:
            self._apply_due(pending, start, now, record)
            clock.sleep(min(EVAL_INTERVAL_S, observe_until - now))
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
        }
        if scenario.outage_during_investigation is not None:
            run["outage_during_investigation"] = scenario.outage_during_investigation.model_dump()
        (out_dir / "run.json").write_text(json.dumps(run, indent=2), encoding="utf-8")
        return out_dir
