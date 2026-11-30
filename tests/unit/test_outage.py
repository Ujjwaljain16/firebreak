"""A run that lost telemetry escalates with its findings, through the team too (D-077)."""

from pathlib import Path
from typing import Any

from firebreak.domain.diagnosis import Hypothesis
from firebreak.domain.records import Evidence
from firebreak.graph import team
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.tools.specs import ToolContext, ToolSpec
from firebreak.tools.telemetry import Window
from tests.unit.test_investigator import LookupArgs, _lookup  # pyright: ignore[reportPrivateUsage]


async def _no_wait(_: float) -> None: ...


async def _gateway(tmp_path: Path, *, outage: bool) -> tuple[ToolGateway, str]:
    spec = ToolSpec("lookup", "Look up a service.", LookupArgs, _lookup, token_cap=200)
    ctx = ToolContext(None, None, None, Window(1000, 2000), 1500)  # type: ignore[arg-type]
    tools = ToolGateway(
        [spec], ctx, JsonlSink[Evidence](tmp_path / "evidence.jsonl"), sleep=_no_wait
    )
    found = await tools.call("lookup", {"service": "cart"})
    assert found.evidence is not None
    if outage:
        await tools.call("lookup", {"service": "down"})
    return tools, found.evidence.id


def _state(**fields: Any) -> team.TeamState:
    return team.TeamState(**fields)  # type: ignore[typeddict-item]


async def test_a_blind_team_cannot_call_it_no_fault(tmp_path: Path) -> None:
    tools, _ = await _gateway(tmp_path, outage=True)
    diagnosis = team.conclude(_state(next="no_fault"), tools)
    assert (diagnosis.status, diagnosis.unavailable) == ("inconclusive", ("lookup",))


async def test_a_blind_team_keeps_only_its_cited_findings(tmp_path: Path) -> None:
    tools, evidence = await _gateway(tmp_path, outage=True)
    cited = Hypothesis(
        service="cart",
        fault_class="dependency_unavailable",
        confidence=0.9,
        evidence_ids=(evidence,),
    )
    uncited = Hypothesis(service="gateway", fault_class="config_error", confidence=0.4)
    diagnosis = team.conclude(_state(next="escalate", hypotheses=[cited, uncited]), tools)
    assert diagnosis.status == "inconclusive"
    assert diagnosis.hypotheses == (cited,)
    assert diagnosis.unavailable == ("lookup",)


async def test_a_team_that_could_see_everything_is_unchanged(tmp_path: Path) -> None:
    tools, _ = await _gateway(tmp_path, outage=False)
    diagnosis = team.conclude(_state(next="no_fault"), tools)
    assert (diagnosis.status, diagnosis.unavailable) == ("no_fault", ())
