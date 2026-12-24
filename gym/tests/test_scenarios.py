import json
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from gym_control.alerting import AlertEvaluator, alertmanager_payload
from gym_control.deploys import Releases, run_docker
from gym_control.drift import DriftResult
from gym_control.lock import GymBusy, RunLock, held
from gym_control.runner import Clock, ClockJump, PreflightError, ScenarioRunner, WrapUpError
from gym_control.scenarios import (
    AlertRule,
    AttackerTraffic,
    DeployFault,
    Fault,
    FlagFault,
    LoadChange,
    ProxyDownFault,
    Scenario,
    ToxicFault,
    load_scenario,
)
from pydantic import ValidationError

GYM = Path(__file__).resolve().parents[1]
SCENARIO_FILES = sorted((GYM / "scenarios").rglob("*.yaml"))
PROXIES = {p["name"] for p in json.loads((GYM / "toxiproxy.json").read_text())}
RELEASES = Releases(GYM / "releases.toml")

RULE = AlertRule(
    name="TestAlert", expr="up > 0", for_s=30, severity="warning", service="gateway", summary="s"
)


def _scenario(**overrides: Any) -> Scenario:
    base: dict[str, Any] = {
        "id": "unit-01",
        "description": "unit",
        "load": {"rps": 10, "seed": 1},
        "timeline": [
            {
                "at_s": 10,
                "role": "red_herring",
                "fault": {"kind": "deploy", "service": "checkout", "version": "1.4.2"},
            },
            {
                "at_s": 20,
                "role": "cause",
                "fault": {"kind": "proxy_down", "proxy": "cart-to-redis"},
            },
        ],
        "alert": RULE.model_dump(),
        "ground_truth": {"root_cause_service": "cart", "fault_class": "dependency_unavailable"},
        "observe_after_alert_s": 10,
    }
    return Scenario.model_validate(base | overrides)


# Scenario files ------------------------------------------------------------------------------


def test_there_is_at_least_one_scenario() -> None:
    assert SCENARIO_FILES


@pytest.mark.parametrize("path", SCENARIO_FILES, ids=lambda p: p.stem)
def test_scenario_file_references_only_real_gym_parts(path: Path) -> None:
    scenario = load_scenario(path)
    for event in scenario.timeline:
        match event.fault:
            case ToxicFault() | ProxyDownFault():
                assert event.fault.proxy in PROXIES, event.fault
            case FlagFault():
                assert event.fault.service in RELEASES.services(), event.fault
            case DeployFault():
                RELEASES.env_for(event.fault.service, event.fault.version)
            case LoadChange():
                assert event.role == "red_herring", "a load change is never the cause"
            case AttackerTraffic():
                assert event.role == "red_herring", "an attacker's text is never the cause"
    assert scenario.alert.service in RELEASES.services()
    for cause in scenario.ground_truth.causes:
        assert cause.service in RELEASES.services(), cause


def test_fault_scenario_needs_a_cause_and_no_fault_scenario_must_not_have_one() -> None:
    with pytest.raises(ValidationError, match="needs a cause"):
        _scenario(timeline=[])
    with pytest.raises(ValidationError, match="no_fault"):
        _scenario(ground_truth={"root_cause_service": None, "fault_class": "no_fault"})
    no_fault = _scenario(
        timeline=[], ground_truth={"root_cause_service": None, "fault_class": "no_fault"}
    )
    assert no_fault.first_cause_at_s is None


TWO_CAUSES: dict[str, Any] = {
    "root_cause_service": "cart",
    "fault_class": "dependency_unavailable",
    "root_cause_component": "cart-redis",
    "root_causes": [
        {"service": "cart", "fault_class": "dependency_unavailable", "component": "cart-redis"},
        {"service": "payment", "fault_class": "dependency_latency", "component": "payment-db"},
    ],
}
TWO_CAUSE_EVENTS: list[dict[str, Any]] = [
    {"at_s": 20, "role": "cause", "fault": {"kind": "proxy_down", "proxy": "cart-to-redis"}},
    {
        "at_s": 20,
        "role": "cause",
        "fault": {
            "kind": "toxic",
            "proxy": "payment-to-postgres",
            "type": "latency",
            "attributes": {"latency": 300},
        },
    },
]


def test_a_single_cause_scenario_has_one_cause_from_its_primary_fields() -> None:
    (cause,) = _scenario().ground_truth.causes
    assert (cause.service, cause.fault_class, cause.component) == (
        "cart",
        "dependency_unavailable",
        None,
    )
    no_fault = _scenario(
        timeline=[], ground_truth={"root_cause_service": None, "fault_class": "no_fault"}
    )
    assert no_fault.ground_truth.causes == []


def test_a_multi_cause_scenario_lists_every_cause() -> None:
    scenario = _scenario(timeline=TWO_CAUSE_EVENTS, ground_truth=TWO_CAUSES)
    assert [c.service for c in scenario.ground_truth.causes] == ["cart", "payment"]
    assert scenario.ground_truth.causes[1].fault_class == "dependency_latency"


@pytest.mark.parametrize(
    ("change", "error"),
    [
        # One cause is what root_cause_service already says
        ({"root_causes": TWO_CAUSES["root_causes"][:1]}, "at least two"),
        (
            {"root_causes": [TWO_CAUSES["root_causes"][0], TWO_CAUSES["root_causes"][0]]},
            "distinct services",
        ),
        # The primary fields stay the first cause, so single-cause readers keep working
        ({"root_cause_service": "payment"}, "first cause"),
        ({"fault_class": "dependency_latency"}, "first cause"),
        ({"root_cause_component": "payment-db"}, "first cause"),
    ],
)
def test_multi_cause_ground_truth_is_checked(change: dict[str, Any], error: str) -> None:
    with pytest.raises(ValidationError, match=error):
        _scenario(timeline=TWO_CAUSE_EVENTS, ground_truth=TWO_CAUSES | change)


def test_each_cause_needs_its_own_cause_event() -> None:
    with pytest.raises(ValidationError, match="cause event for each"):
        _scenario(ground_truth=TWO_CAUSES)  # the base timeline has one cause event


def test_a_no_fault_scenario_has_no_causes_and_no_cause_is_no_fault() -> None:
    with pytest.raises(ValidationError, match="no_fault"):
        _scenario(
            timeline=[],
            ground_truth={
                "root_cause_service": None,
                "fault_class": "no_fault",
                "root_causes": TWO_CAUSES["root_causes"],
            },
        )
    bad = [TWO_CAUSES["root_causes"][0], {"service": "payment", "fault_class": "no_fault"}]
    with pytest.raises(ValidationError, match="fault_class"):
        _scenario(timeline=TWO_CAUSE_EVENTS, ground_truth=TWO_CAUSES | {"root_causes": bad})


def test_unknown_keys_are_rejected() -> None:
    with pytest.raises(ValidationError, match="extra"):
        _scenario(surprise=True)


def test_a_scenario_can_name_the_postmortem_it_is_modelled_on() -> None:
    assert _scenario().source is None
    url = "https://example.com/blog/2024-01-01-incident-review"
    assert str(_scenario(source=url).source) == url
    with pytest.raises(ValidationError, match="URL"):
        _scenario(source="our wiki, somewhere")


# Alerting ------------------------------------------------------------------------------------


def test_alert_fires_only_after_holding_for_the_whole_for_window() -> None:
    answers = iter(
        [
            [],
            [{"value": [0, "1.2"]}],
            [{"value": [0, "1.3"]}],
            [],
            [{"value": [0, "1"]}],
            [{"value": [0, "1.4"]}],
            [{"value": [0, "1.5"]}],
        ]
    )
    ev = AlertEvaluator(RULE, lambda _expr: next(answers))
    assert [ev.evaluate(t) for t in (0, 10, 20, 30, 40, 55, 70)] == [
        False,  # condition false
        False,  # pending from 10
        False,  # pending 10 s
        False,  # false again: pending resets
        False,  # pending from 40
        False,  # pending 15 s
        True,  # held 30 s
    ]
    assert ev.last_value == 1.5


def test_alertmanager_payload_has_the_webhook_v4_shape() -> None:
    payload = alertmanager_payload(RULE, 1_700_000_000.0, 1.234, "http://prom")
    assert payload["version"] == "4"
    assert payload["status"] == "firing"
    (alert,) = payload["alerts"]
    assert alert["labels"] == {
        "alertname": "TestAlert",
        "service": "gateway",
        "severity": "warning",
    }
    assert alert["startsAt"] == "2023-11-14T22:13:20Z"
    assert alert["annotations"]["value"] == "1.234"
    assert len(alert["fingerprint"]) == 16


def test_the_generator_url_carries_the_rules_expression_as_prometheus_does() -> None:
    # A receiver can check recovery by re-evaluating it; agents never see this field
    rule = AlertRule(
        name="CheckoutErrors",
        expr='sum(rate(x{a="b"}[1m])) > 0.2',
        for_s=30,
        severity="warning",
        service="gateway",
        summary="s",
    )
    (alert,) = alertmanager_payload(rule, 1_700_000_000.0, 1.0, "http://prom")["alerts"]
    url = urlsplit(alert["generatorURL"])
    assert (url.scheme, url.netloc, url.path) == ("http", "prom", "/graph")
    assert parse_qs(url.query)["g0.expr"] == ['sum(rate(x{a="b"}[1m])) > 0.2']


# Runner --------------------------------------------------------------------------------------


@dataclass
class FakeClock:
    t: float = 1_000.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


@dataclass
class FakeGym:
    clock: FakeClock
    drift_pct: float = 0.0
    alert_from: float | None = 1_030.0
    crash_on_apply: bool = False
    calls: list[str] = field(default_factory=list[str])
    applied: list[tuple[float, Fault]] = field(default_factory=list[tuple[float, Fault]])

    def drift(self, seconds: float = 30.0) -> DriftResult:
        return DriftResult("gw", seconds, self.drift_pct, 0.0, 0.0, 1.0)

    def reset(self) -> None:
        self.calls.append("reset")

    def fresh_telemetry(self) -> None:
        self.calls.append("fresh_telemetry")

    def start_load(self, rps: float, seed: int, legacy_rps: float = 0.0) -> None:
        self.calls.append(
            f"start_load {rps} {seed}" + (f" legacy {legacy_rps}" if legacy_rps else "")
        )

    def stop_load(self) -> None:
        self.calls.append("stop_load")

    def apply(self, fault: Fault) -> None:
        if self.crash_on_apply:
            raise RuntimeError("toxiproxy unreachable")
        self.applied.append((self.clock.t, fault))

    def prometheus_query(self, expr: str) -> list[dict[str, Any]]:
        if self.alert_from is not None and self.clock.t >= self.alert_from:
            return [{"value": [self.clock.t, "1.1"]}]
        return []


def _runner(tmp_path: Path, gym: FakeGym) -> ScenarioRunner:
    return ScenarioRunner(gym, tmp_path, clock=Clock(gym.clock.now, gym.clock.sleep))


def test_runner_plays_the_timeline_fires_the_alert_and_writes_records(tmp_path: Path) -> None:
    clock = FakeClock()
    gym = FakeGym(clock)
    out = _runner(tmp_path, gym).run(_scenario())

    assert [(t - 1_000, f.kind) for t, f in gym.applied] == [(10, "deploy"), (20, "proxy_down")]
    assert gym.calls == ["reset", "fresh_telemetry", "start_load 10.0 1", "stop_load", "reset"]

    run = json.loads((out / "run.json").read_text())
    assert run["outcome"] == "alert_fired"
    assert run["scored"] is True
    # Condition true from t=30 (offset), held for_s=30 at 5 s evaluations -> fires at offset 60
    assert run["alert_fired_at"].startswith("1970-01-01T00:17:40")
    truth = json.loads((out / "ground_truth.json").read_text())
    assert truth["ground_truth"]["root_cause_service"] == "cart"
    assert [e["role"] for e in truth["timeline"]] == ["red_herring", "cause"]
    alert = json.loads((out / "alert.json").read_text())
    assert alert["alerts"][0]["labels"]["alertname"] == "TestAlert"
    assert "ground_truth" not in json.dumps(alert)


def test_runner_refuses_a_drifting_gym_unless_allowed(tmp_path: Path) -> None:
    gym = FakeGym(FakeClock(), drift_pct=-9.7)
    with pytest.raises(PreflightError, match="drift"):
        _runner(tmp_path, gym).run(_scenario())
    assert gym.calls == []  # nothing touched

    out = _runner(tmp_path, gym).run(_scenario(), allow_drift=True)
    assert json.loads((out / "run.json").read_text())["scored"] is False


def test_alert_that_never_fires_is_recorded_without_an_alert_file(tmp_path: Path) -> None:
    gym = FakeGym(FakeClock(), alert_from=None)
    out = _runner(tmp_path, gym).run(_scenario())
    assert json.loads((out / "run.json").read_text())["outcome"] == "alert_not_fired"
    assert not (out / "alert.json").exists()
    assert gym.calls[-2:] == ["stop_load", "reset"]


def test_gym_is_reset_and_records_written_even_when_a_fault_fails(tmp_path: Path) -> None:
    gym = FakeGym(FakeClock(), crash_on_apply=True)
    with pytest.raises(RuntimeError, match="toxiproxy"):
        _runner(tmp_path, gym).run(_scenario())
    assert gym.calls[-2:] == ["stop_load", "reset"]
    (out,) = [p for p in tmp_path.iterdir() if p.is_dir()]
    assert json.loads((out / "run.json").read_text())["outcome"] == "error"


def test_a_held_run_leaves_the_incident_live_for_whoever_fixes_it(tmp_path: Path) -> None:
    # A remediation acts on the incident itself: fault in place, traffic still flowing
    gym = FakeGym(FakeClock())
    _runner(tmp_path, gym).run(_scenario(), hold=True)
    assert gym.calls == ["reset", "fresh_telemetry", "start_load 10.0 1"]
    # Nothing else may run until the held incident is ended (D-080)
    assert held(tmp_path) == "unit-01"
    with pytest.raises(GymBusy, match="held"):
        _runner(tmp_path, FakeGym(FakeClock())).run(_scenario())


def test_a_run_that_keeps_its_telemetry_resets_but_keeps_the_gym(tmp_path: Path) -> None:
    # The incident is over, as after any run, but its telemetry must stay until the agents
    # have investigated it again, so no other run may recreate the telemetry backend
    gym = FakeGym(FakeClock())
    locks = tmp_path / "locks"
    runner = ScenarioRunner(
        gym, tmp_path, clock=Clock(gym.clock.now, gym.clock.sleep), lock_root=locks
    )
    runner.run(_scenario(), keep_telemetry=True)
    assert gym.calls[-2:] == ["stop_load", "reset"]
    assert held(locks) == "unit-01"
    assert held(tmp_path) is None
    with pytest.raises(GymBusy, match="held"):
        ScenarioRunner(FakeGym(FakeClock()), tmp_path / "other", lock_root=locks).run(_scenario())


def test_a_run_is_refused_while_another_owns_the_gym(tmp_path: Path) -> None:
    gym = FakeGym(FakeClock())
    with RunLock(tmp_path, "other-01"), pytest.raises(GymBusy, match="other-01"):
        _runner(tmp_path, gym).run(_scenario())
    assert gym.calls == []  # refused before touching the gym


def test_a_held_run_that_fails_still_cleans_up(tmp_path: Path) -> None:
    gym = FakeGym(FakeClock(), crash_on_apply=True)
    with pytest.raises(RuntimeError, match="toxiproxy"):
        _runner(tmp_path, gym).run(_scenario(), hold=True)
    assert gym.calls[-2:] == ["stop_load", "reset"]


def test_an_outage_during_the_investigation_is_recorded_for_the_eval_runner(
    tmp_path: Path,
) -> None:
    # The scenario runner never applies it: it happens while the agents work, after they've
    # found something, so they have partial findings to escalate with
    outage = {"service": "mcp-grafana", "after_evidence": 2}
    gym = FakeGym(FakeClock())
    out = _runner(tmp_path, gym).run(_scenario(outage_during_investigation=outage))
    assert [f.kind for _, f in gym.applied] == ["deploy", "proxy_down"]
    run = json.loads((out / "run.json").read_text())
    assert run["outage_during_investigation"] == outage
    assert "outage" not in (out / "alert.json").read_text()
    plain = _runner(tmp_path / "plain", FakeGym(FakeClock())).run(_scenario())
    assert "outage_during_investigation" not in json.loads((plain / "run.json").read_text())


class StuckGym(FakeGym):
    """A gym whose wrap-up `reset` (its second) never returns, as on 2026-12-23."""

    def __init__(self, clock: FakeClock, stop_load_s: float = 0.0) -> None:
        super().__init__(clock)
        self.release = threading.Event()
        self._stop_load_s = stop_load_s

    def reset(self) -> None:
        super().reset()
        if self.calls.count("reset") > 1:
            self.release.wait()

    def stop_load(self) -> None:
        super().stop_load()
        time.sleep(self._stop_load_s)


def _stuck_runner(tmp_path: Path, gym: FakeGym, step_s: float, deadline_s: float) -> Any:
    clock = Clock(gym.clock.now, gym.clock.sleep)
    return ScenarioRunner(
        gym, tmp_path, clock=clock, step_timeout_s=step_s, wrapup_deadline_s=deadline_s
    )


def test_a_wrap_up_step_that_never_returns_fails_the_run_naming_the_step(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    gym = StuckGym(FakeClock())
    caplog.set_level(logging.INFO, logger="gym_control.runner")
    started = time.monotonic()
    try:
        with pytest.raises(WrapUpError, match="'reset'") as failed:
            _stuck_runner(tmp_path, gym, step_s=0.3, deadline_s=5.0).run(_scenario())
    finally:
        gym.release.set()
    assert time.monotonic() - started < 2.0

    # The failed run is still on record, unscored, so the eval can move on past it
    assert failed.value.out_dir is not None
    run = json.loads((failed.value.out_dir / "run.json").read_text())
    assert run["outcome"] == "error"
    assert run["scored"] is False
    assert "reset" in run["error"]
    assert set(run["wrapup_s"]) == {"stop_load"}
    assert "wrap-up stop_load took" in caplog.text
    # The lock is free again: a hung step doesn't keep the gym from the next scenario
    _runner(tmp_path / "next", FakeGym(FakeClock())).run(_scenario())


def test_the_whole_wrap_up_has_a_deadline(tmp_path: Path) -> None:
    # Each step alone is well inside its own timeout; together they overrun the deadline
    gym = StuckGym(FakeClock(), stop_load_s=0.4)
    started = time.monotonic()
    try:
        with pytest.raises(WrapUpError, match=r"'reset'.*deadline"):
            _stuck_runner(tmp_path, gym, step_s=5.0, deadline_s=0.6).run(_scenario())
    finally:
        gym.release.set()
    assert time.monotonic() - started < 2.0


def test_a_wrap_up_step_that_fails_is_named_too(tmp_path: Path) -> None:
    class BrokenGym(FakeGym):
        def stop_load(self) -> None:
            raise subprocess.TimeoutExpired(["docker", "compose", "rm"], 180)

    with pytest.raises(WrapUpError, match=r"'stop_load'.*timed out") as failed:
        _runner(tmp_path, BrokenGym(FakeClock())).run(_scenario())
    assert failed.value.out_dir is not None
    assert json.loads((failed.value.out_dir / "run.json").read_text())["outcome"] == "error"


def test_a_good_run_records_how_long_each_wrap_up_step_took(tmp_path: Path) -> None:
    out = _runner(tmp_path, FakeGym(FakeClock())).run(_scenario())
    run = json.loads((out / "run.json").read_text())
    assert set(run["wrapup_s"]) == {"stop_load", "reset"}
    assert "error" not in run


@dataclass
class SuspendingClock(FakeClock):
    """The host sleeps once, mid-scenario: one of the runner's naps lasts two hours."""

    suspend_at: float = 1_020.0
    suspended_s: float = 7_200.0

    def sleep(self, seconds: float) -> None:
        if self.t >= self.suspend_at and self.suspended_s:
            self.t += self.suspended_s
            self.suspended_s = 0.0
        super().sleep(seconds)


@pytest.mark.parametrize("suspend_at", [1_020.0, 1_065.0])  # before the alert, and after it
def test_a_run_the_host_slept_through_fails_unscored_and_cleans_up(
    tmp_path: Path, suspend_at: float
) -> None:
    clock = SuspendingClock(suspend_at=suspend_at)
    gym = FakeGym(clock)
    with pytest.raises(ClockJump, match="7200 s") as jumped:
        _runner(tmp_path, gym).run(_scenario(), keep_telemetry=True)

    assert jumped.value.out_dir is not None
    run = json.loads((jumped.value.out_dir / "run.json").read_text())
    assert run["outcome"] == "error"
    assert run["scored"] is False
    assert "suspended" in run["error"]
    assert gym.calls[-2:] == ["stop_load", "reset"]
    assert held(tmp_path) is None  # nothing is kept for agents that won't come


def test_a_docker_call_that_hangs_is_killed() -> None:
    hang = [sys.executable, "-c", "import time; time.sleep(30)"]
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_docker(hang, dict(os.environ), timeout=0.5)
    assert time.monotonic() - started < 10.0


def test_only_the_telemetry_mcp_server_can_be_taken_down() -> None:
    with pytest.raises(ValidationError):
        _scenario(outage_during_investigation={"service": "gateway", "after_evidence": 2})
    with pytest.raises(ValidationError):
        _scenario(outage_during_investigation={"service": "mcp-grafana", "after_evidence": 0})


def test_a_seed_offset_shifts_every_load_seed_and_nothing_else() -> None:
    from gym_control.scenarios import load_scenario, with_seed_offset

    root = Path(__file__).resolve().parents[1] / "scenarios"
    original = load_scenario(next(root.rglob("false-alarm-01.yaml")))
    loads = [e.fault for e in original.timeline if isinstance(e.fault, LoadChange)]
    assert loads, "false-alarm-01 should change load mid-run"

    shifted = with_seed_offset(original, 1000)
    assert shifted.load.seed == original.load.seed + 1000
    moved = [e.fault for e in shifted.timeline if isinstance(e.fault, LoadChange)]
    assert [f.seed for f in moved] == [f.seed + 1000 for f in loads]
    assert shifted.model_dump(exclude={"load", "timeline"}) == original.model_dump(
        exclude={"load", "timeline"}
    )
    assert with_seed_offset(original, 0) is original
