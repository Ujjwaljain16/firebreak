"""`firebreak doctor`: is this install ready to investigate an incident in your stack?

Each check asks what an investigation would ask, through the same clients, and says how to
fix what fails. Warnings don't fail the run: they mean weaker answers, not none.
"""

import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from firebreak.tools.deploys import DeploySource
from firebreak.tools.specs import ToolContext
from firebreak.tools.telemetry import TelemetryError, Window

type Status = Literal["ok", "warn", "fail"]
PLACEHOLDER = "change-me"


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str
    fix: str = ""


def _secret(env: Mapping[str, str], name: str, why: str) -> Check:
    value = env.get(name, "")
    if not value or value.startswith(PLACEHOLDER):
        return Check(name, "fail", "not set", f"set {name} in .env to a long random string ({why})")
    return Check(name, "ok", "set")


def config_checks(env: Mapping[str, str]) -> list[Check]:
    checks = [
        _secret(env, "FIREBREAK_WEBHOOK_SECRET", "it signs alerts"),
        _secret(env, "FIREBREAK_API_TOKEN", "it signs you in to the dashboard"),
    ]
    if am := env.get("FIREBREAK_ALERTMANAGER_TOKEN"):
        ok = not am.startswith(PLACEHOLDER)
        checks.append(
            Check(
                "FIREBREAK_ALERTMANAGER_TOKEN",
                "ok" if ok else "fail",
                "set: Alertmanager can post alerts directly" if ok else "still the placeholder",
                "" if ok else "use the same long random string as in your alertmanager.yml",
            )
        )
    return checks


async def _probe(
    name: str, unit: str, ask: Callable[[], Awaitable[int]], empty: Check, fix: str
) -> Check:
    try:
        found = await ask()
    except TelemetryError as exc:
        return Check(name, "fail", str(exc)[:200], fix)
    if found == 0:
        return Check(name, empty.status, empty.detail, empty.fix)
    return Check(name, "ok", f"{found} {unit} in the last hour")


async def telemetry_checks(ctx: ToolContext, where: Mapping[str, str]) -> list[Check]:
    label = ctx.service_label
    selector = f'{{{label}=~".+"}}'

    async def metrics() -> int:
        return len(await ctx.prometheus.metric_names(ctx.window))

    async def labelled_series() -> int:
        return len(await ctx.prometheus.range(f"count by ({label}) ({selector})", ctx.window, 60))

    async def logs() -> int:
        return len(await ctx.loki.query(selector, ctx.window, limit=5))

    async def traces() -> int:
        return len(await ctx.tempo.search("{}", ctx.window, limit=5))

    reach = "check the address and login in .env (FIREBREAK_{0}_URL, _TOKEN or _USER)"
    return [
        await _probe(
            f"metrics ({where['prometheus']})",
            "metric names",
            metrics,
            Check("metrics", "fail", "no metrics in the last hour", "is anything scraped?"),
            reach.format("PROMETHEUS"),
        ),
        await _probe(
            f"services on metrics (label {label})",
            "services",
            labelled_series,
            Check(
                f"services on metrics (label {label})",
                "fail",
                f"no series carry {label}",
                "set FIREBREAK_SERVICE_LABEL to the label your services use (e.g. app or job)",
            ),
            reach.format("PROMETHEUS"),
        ),
        await _probe(
            f"logs ({where['loki']})",
            "log lines (sampled)",
            logs,
            Check(
                "logs",
                "warn",
                f"no log streams carry {label} in the last hour",
                "the agent can't read logs per service; check FIREBREAK_SERVICE_LABEL",
            ),
            reach.format("LOKI"),
        ),
        await _probe(
            f"traces ({where['tempo']})",
            "traces (sampled)",
            traces,
            Check(
                "traces", "warn", "no traces in the last hour", "the agent can't follow requests"
            ),
            reach.format("TEMPO"),
        ),
    ]


async def deploy_check(source: DeploySource, now: float) -> Check:
    week = Window(now - 7 * 86400, now)
    try:
        found = await source.events(week)
    except TelemetryError as exc:
        return Check("deploy history", "fail", str(exc)[:200], "check FIREBREAK_DEPLOYS's source")
    if not found:
        return Check(
            "deploy history",
            "warn",
            "no deploys in the last 7 days",
            "without it Firebreak can't tie an incident to a change: set FIREBREAK_DEPLOYS "
            "(kubernetes, github) or log deploy-pipeline lines (see the README)",
        )
    return Check("deploy history", "ok", f"{len(found)} deploys in the last 7 days")


async def model_check(profile: str, ping: Callable[[], Awaitable[str]] | None) -> Check:
    name = f"model ({profile})"
    if ping is None:
        return Check(name, "warn", "not called (--no-model)")
    try:
        model = await ping()
    except Exception as exc:
        why = f"{type(exc).__name__}: {str(exc)[:160]}"
        return Check(name, "fail", why, "set ANTHROPIC_API_KEY, or FIREBREAK_MODEL_PROFILE")
    return Check(name, "ok", f"{model} answered")


def last_hour(now: float | None = None) -> Window:
    end = time.time() if now is None else now
    return Window(end - 3600, end)


def render(checks: Sequence[Check]) -> str:
    marks = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}
    lines: list[str] = []
    for c in checks:
        lines.append(f"{marks[c.status]}  {c.name}: {c.detail}")
        if c.fix:
            lines.append(f"      fix: {c.fix}")
    failed = sum(c.status == "fail" for c in checks)
    warned = sum(c.status == "warn" for c in checks)
    verdict = "ready to investigate" if not failed else f"{failed} to fix before investigating"
    lines.append(f"\n{verdict}" + (f" ({warned} warnings)" if warned else ""))
    return "\n".join(lines) + "\n"
