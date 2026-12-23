from typing import Any

from firebreak.api import doctor
from firebreak.tools.specs import ToolContext
from firebreak.tools.telemetry import DeployEvent, LogLine, Series, TelemetryError, Window

NOW = 1_766_000_000.0
WINDOW = doctor.last_hour(NOW)


class _Metrics:
    def __init__(self, names: int, services: int, down: bool = False) -> None:
        self.names, self.services, self.down = names, services, down
        self.asked: list[str] = []

    async def metric_names(self, window: Window) -> list[str]:
        if self.down:
            raise TelemetryError("http://p unreachable: ConnectError", kind="unavailable")
        return [f"m{i}" for i in range(self.names)]

    async def range(self, expr: str, window: Window, step_s: float = 15.0) -> list[Series]:
        self.asked.append(expr)
        if self.down:
            raise TelemetryError("http://p unreachable: ConnectError", kind="unavailable")
        return [Series({"app": f"s{i}"}, [(window.end, 1.0)]) for i in range(self.services)]


class _Logs:
    def __init__(self, lines: int) -> None:
        self.lines = lines

    async def query(self, logql: str, window: Window, limit: int = 1000) -> list[LogLine]:
        return [LogLine({}, window.end, "x")] * self.lines


class _Traces:
    async def search(self, traceql: str, window: Window, limit: int = 20) -> list[Any]:
        return []

    async def trace(self, trace_id: str) -> list[Any]:
        return []


class _Deploys:
    def __init__(self, found: int) -> None:
        self.found = found

    async def events(self, window: Window) -> list[DeployEvent]:
        return [DeployEvent(window.end, "cart", "2", "1")] * self.found


def _ctx(metrics: _Metrics, logs: int = 3) -> ToolContext:
    return ToolContext(metrics, _Logs(logs), _Traces(), WINDOW, WINDOW.end, service_label="app")


WHERE = {"prometheus": "http://p", "loki": "http://l", "tempo": "http://t"}


async def test_a_healthy_stack_passes_and_empty_optional_signals_only_warn() -> None:
    metrics = _Metrics(names=40, services=5)
    checks = await doctor.telemetry_checks(_ctx(metrics), WHERE)
    status = {c.name: c.status for c in checks}
    assert status == {
        "metrics (http://p)": "ok",
        "services on metrics (label app)": "ok",
        "logs (http://l)": "ok",
        "traces (http://t)": "warn",
    }
    assert any("count by (app)" in q for q in metrics.asked)
    assert "5 services" in checks[1].detail


async def test_a_wrong_label_fails_and_says_which_setting_to_change() -> None:
    checks = await doctor.telemetry_checks(_ctx(_Metrics(names=40, services=0), logs=0), WHERE)
    services = checks[1]
    assert services.status == "fail"
    assert "FIREBREAK_SERVICE_LABEL" in services.fix


async def test_an_unreachable_backend_fails_with_the_login_settings_to_check() -> None:
    checks = await doctor.telemetry_checks(_ctx(_Metrics(0, 0, down=True)), WHERE)
    assert checks[0].status == "fail"
    assert "ConnectError" in checks[0].detail
    assert "FIREBREAK_PROMETHEUS_URL" in checks[0].fix


async def test_no_deploys_warns_and_a_model_failure_fails() -> None:
    assert (await doctor.deploy_check(_Deploys(0), NOW)).status == "warn"
    assert (await doctor.deploy_check(_Deploys(2), NOW)).detail == "2 deploys in the last 7 days"

    async def refused() -> str:
        raise RuntimeError("HTTP 401")

    async def answered() -> str:
        return "claude-haiku-5-5"

    assert (await doctor.model_check("anthropic", refused)).status == "fail"
    assert (await doctor.model_check("anthropic", answered)).detail == "claude-haiku-5-5 answered"
    assert (await doctor.model_check("anthropic", None)).status == "warn"


def test_placeholder_secrets_fail_and_the_summary_counts_what_to_fix() -> None:
    checks = doctor.config_checks(
        {
            "FIREBREAK_WEBHOOK_SECRET": "change-me-to-a-long-random-string",
            "FIREBREAK_API_TOKEN": "x" * 40,
        }
    )
    assert [c.status for c in checks] == ["fail", "ok"]
    rendered = doctor.render([*checks, doctor.Check("traces", "warn", "none")])
    assert "FAIL  FIREBREAK_WEBHOOK_SECRET: not set" in rendered
    assert rendered.rstrip().endswith("1 to fix before investigating (1 warnings)")
