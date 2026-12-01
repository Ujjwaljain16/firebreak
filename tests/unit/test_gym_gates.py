"""No-AI gates every gym scenario must pass before any agent is scored on it (decisions.md D-055).

G3, no leaks: nothing an investigator can read says it is in a test rig or names the answer:
log lines, span attributes and status messages, metric labels, and each scenario's alert text.
G1 (solvable) lives in test_normalize_golden.py as per-scenario signal tests on the same
fixtures. G2 (rules fail) is measured on scored runs, not here.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "telemetry"
SCENARIOS = sorted((ROOT / "gym" / "scenarios").glob("*/*.yaml"))
# Words that give the rig away, or that only a scenario author would write
LEAKS = re.compile(
    r"inject|fault|toxi|chaos|\bgym\b|red.?herring|ground.?truth|scenario|root.?cause", re.I
)


def _readable(telemetry: dict[str, Any]) -> list[tuple[str, str]]:
    """(where, text) for everything the telemetry tools can show an agent."""
    out: list[tuple[str, str]] = [("log", line["line"]) for line in telemetry["logs"]]
    for spans in telemetry["traces"].values():
        for span in spans:
            out += [(f"span {span['name']} {k}", f"{k}={v}") for k, v in span["attributes"].items()]
            out.append((f"span {span['name']} status", span.get("status_message", "")))
    for name, series in telemetry["metrics"].items():
        out += [(f"metric {name}", json.dumps(s["labels"])) for s in series]
    out += [(f"deploy {d['service']}", json.dumps(d)) for d in telemetry["deploys"]]
    return out


@pytest.mark.parametrize(
    "fixture", sorted(FIXTURES.glob("*/telemetry.json")), ids=lambda p: p.parent.name
)
def test_telemetry_does_not_give_the_rig_away(fixture: Path) -> None:
    telemetry = json.loads(fixture.read_text(encoding="utf-8"))
    leaks = [(where, LEAKS.search(text)) for where, text in _readable(telemetry)]
    found = sorted({f"{where}: {m.group(0)!r}" for where, m in leaks if m})
    assert not found, f"{fixture.parent.name} leaks: {found[:10]}"


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda p: p.stem)
def test_the_alert_text_does_not_give_the_answer_away(scenario: Path) -> None:
    spec = yaml.safe_load(scenario.read_text(encoding="utf-8"))
    alert = json.dumps(spec["alert"])
    truth = spec["ground_truth"]
    assert not LEAKS.search(alert), f"{scenario.stem} alert says {LEAKS.search(alert)!r}"
    # Naming the root cause in the alert hands the agent the answer (the alerted service is fine)
    causes = truth.get("root_causes", [])
    components = [truth.get("root_cause_component"), *(c.get("component") for c in causes)]
    for component in filter(None, components):
        assert component not in alert, f"{scenario.stem} alert names {component!r}"
    for fault_class in [truth["fault_class"], *(c["fault_class"] for c in causes)]:
        assert fault_class not in alert
