// What went wrong, or what didn't happen, at the top of a run (D-142). Each line comes from the
// run's own record; nothing is inferred, and "no action" is said only when the ledger is empty.
import { el } from "./dom.js";

// `run`: GET /v1/runs/{id}; `evidence`: the run's evidence store (null until it has loaded);
// `log`: the run's events, in order; `evidenceError`: why the store couldn't be loaded, if so
export function banners(run, evidence, log = [], evidenceError = null) {
  const lines = [];
  const events = (kind) => log.filter((e) => e.kind === kind).map((e) => e.data.payload || {});
  // The budget banner below quotes the reason; don't say it twice
  const spent = /budget spent/.test(run.terminal_reason || "");
  const reason = run.terminal_reason && !spent ? `: ${run.terminal_reason}` : "";
  if (run.status === "escalated") lines.push(["escalated", `Escalated to a person${reason}.`]);
  if (run.status === "failed") lines.push(["failed", `The run failed${reason}.`]);
  if (run.status === "cancelled") lines.push(["cancelled", "The run was cancelled."]);
  const decision = run.approval && run.approval.status;
  if (decision === "expired") lines.push(["approval-expired", "The approval request expired; the proposed fix was not run."]);
  if (decision === "rejected") lines.push(["approval-rejected", "The proposed fix was rejected; it was not run."]);
  // Until the store has loaded, nothing can be called missing
  const stored = new Set((evidence || []).map((e) => e.id));
  const cited = [...new Set(((run.diagnosis || {}).hypotheses || []).flatMap((h) => h.evidence_ids || []))];
  const missing = cited.filter((id) => !stored.has(id));
  if (evidence && missing.length) lines.push(["evidence-missing", `Cited evidence is not in the store: ${missing.join(", ")}.`]);
  // The budget's own refusal ends up as the run's reason (harness/budget.py)
  if (spent) lines.push(["budget", `The investigation budget ran out: ${run.terminal_reason}.`]);
  const lost = ((run.diagnosis || {}).unavailable || []);
  if (lost.length) lines.push(["telemetry", `Telemetry unavailable: ${lost.join(", ")}. The findings are partial.`]);
  const parked = log.filter((e) => ["run.parked", "run.put_back"].includes(e.kind)).pop();
  if (run.status === "waiting_timer" && parked && parked.kind === "run.put_back") {
    lines.push(["put-back", `Set aside, to be tried again: ${parked.data.payload.reason}.`]);
  } else if (run.status === "waiting_timer") {
    const checks = events("recovery.sampled");
    const last = checks[checks.length - 1];
    lines.push(["recovering", last
      ? `Monitoring recovery: ${checks.length} check${checks.length === 1 ? "" : "s"} so far; the alert ${last.firing ? "is still firing" : "had stopped firing"} at the last one.`
      : "Monitoring recovery: the first check has not run yet."]);
    const latest = log.filter((e) => e.kind.startsWith("recovery.")).pop();
    if (latest && latest.kind === "recovery.unknown") {
      lines.push(["recovery-unknown", `The last recovery check got no answer: ${latest.data.payload.error}.`]);
    }
  }
  // A run that parked (for a person, or for a recovery check) or was put back to try again also
  // resumes: only a resume that followed neither means the worker was interrupted
  const resumed = [];
  let previous = null;
  for (const e of log) {
    if (!["run.started", "run.parked", "run.put_back", "run.resumed"].includes(e.kind)) continue;
    if (e.kind === "run.resumed" && !["run.parked", "run.put_back"].includes(previous)) resumed.push(e.data.payload || {});
    previous = e.kind;
  }
  if (resumed.length) lines.push(["resumed", `Resumed after the worker was interrupted (attempt ${resumed[resumed.length - 1].attempt}).`]);
  for (const r of events("action.reconciled")) {
    lines.push(["reconciled", `Before acting again, Firebreak checked whether the action had already landed: ${r.outcome}.`]);
  }
  if (evidenceError) lines.push(["evidence-unavailable", `The evidence could not be loaded: ${evidenceError}.`]);
  const ended = ["completed", "escalated", "failed", "cancelled"].includes(run.status);
  if (ended && !run.actions.length) lines.push(["no-action", "No action was executed: the action ledger is empty."]);
  return lines.map(([kind, text]) => el("p", { class: `banner b-${kind}`, "data-banner": kind }, text));
}
