"""A postmortem draft written only from a run's record.

Every claim cites where it came from: `[e12]` is the run's event with seq 12, `[ev-...]` an
evidence item. Nothing is generated, so the draft can't say more than the run recorded; the
team writes what the record can't know (impact, follow-ups) in the sections left for them.
`uncited` is the check: it returns every claim line that cites nothing or cites what isn't
in the record.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from firebreak.domain.records import Evidence
from firebreak.harness.run_events import Event

CITATION = re.compile(r"\[(e\d+|ev-[0-9a-z]+)\]")
FOR_PEOPLE = "_For the team to write._"


def _when(event: Event) -> str:
    return event.at.strftime("%H:%M:%S UTC")


def _timeline_line(e: Event) -> str | None:
    p = e.payload
    said = {
        "run.started": "Firebreak started investigating.",
        "run.resumed": "A worker resumed the run after an interruption.",
        "remediation.none": f"No fix was proposed: {p.get('reason', 'no reason recorded')}.",
        "policy.decided": f"Policy said {p.get('verdict')}: {'; '.join(p.get('reasons', []))}.",
        "approval.requested": f"A person's approval was requested, until {p.get('expires_at')}.",
        "approval.decided": f"{p.get('by')} {p.get('decision')} the fix"
        + (f": {p['reason']}." if p.get("reason") else "."),
        "action.executing": "The fix started.",
        "recovery.unknown": f"Recovery could not be checked: {p.get('error')}.",
        "run.put_back": f"The run was set aside to try again later: {p.get('reason')}.",
        "recovery.checked": "The alert stopped firing."
        if p.get("recovered")
        else "The alert still fired after the fix.",
        "run.finished": f"The run ended {p.get('status')}"
        + (f": {p['terminal_reason']}." if p.get("terminal_reason") else "."),
    }
    if e.kind in ("remediation.proposed", "remediation.undo_proposed"):
        undo = "An undo" if e.kind == "remediation.undo_proposed" else "A fix"
        params = ", ".join(f"{k} {v}" for k, v in sorted(p.get("params", {}).items()))
        what = f"{p.get('action_type')} on {p.get('target_service')}"
        return f"{undo} was proposed: {what}" + (f" ({params})." if params else ".")
    return said.get(e.kind)


def draft(
    run_id: str,
    alert: Mapping[str, Any],
    diagnosis: Mapping[str, Any] | None,
    events: Sequence[Event],
    evidence: Sequence[Evidence],
) -> str:
    name = alert.get("commonLabels", {}).get("alertname", "an alert")
    known = {e.id for e in evidence}
    finished = next((e for e in reversed(events) if e.kind == "run.finished"), None)
    lines = [f"# Postmortem draft: {name}", "", f"Run `{run_id}`. Drafted from its record.", ""]

    lines += ["## Timeline", ""]
    for e in events:
        if text := _timeline_line(e):
            lines.append(f"- {_when(e)}: {text} [e{e.seq}]")

    lines += ["", "## Cause", ""]
    hypotheses = (diagnosis or {}).get("hypotheses", [])
    if finished is None or not hypotheses:
        lines.append(FOR_PEOPLE + " The run recorded no diagnosis.")
    else:
        source = f"[e{finished.seq}]"
        for rank, h in enumerate(hypotheses):
            cites = "".join(f"[{i}]" for i in h.get("evidence_ids", []) if i in known)
            lead = "The likeliest cause was" if rank == 0 else "Also considered:"
            summary = f": {h['summary']}" if h.get("summary") else ""
            lines.append(
                f"- {lead} {h['fault_class']} in {h['service']}, confidence "
                f"{h['confidence']:.2f}{summary} {source}{cites}"
            )

    cited = [e for e in evidence if any(e.id in h.get("evidence_ids", []) for h in hypotheses)]
    lines += ["", "## Evidence", ""]
    for e in cited or evidence[:10]:
        args = ", ".join(f"{k}={v}" for k, v in sorted(e.args.items()))[:160]
        lines.append(f"- `{e.tool}({args})` at {e.at.strftime('%H:%M:%S UTC')} [{e.id}]")
    if not evidence:
        lines.append(FOR_PEOPLE + " The run gathered no evidence.")

    lines += ["", "## Impact", "", FOR_PEOPLE, "", "## Follow-ups", "", FOR_PEOPLE, ""]
    return "\n".join(lines)


def uncited(markdown: str, events: Iterable[Event], evidence: Iterable[Evidence]) -> list[str]:
    """Claim lines that cite nothing, or cite an event or evidence id the run doesn't have.
    Headings, blank lines, the opening line and the sections left for people aren't claims."""
    known = {f"e{e.seq}" for e in events} | {e.id for e in evidence}
    bad: list[str] = []
    for line in markdown.splitlines():
        if not line.strip() or line.startswith(("#", "Run `", FOR_PEOPLE)):
            continue
        cites = CITATION.findall(line)
        if not cites or any(c not in known for c in cites):
            bad.append(line)
    return bad
