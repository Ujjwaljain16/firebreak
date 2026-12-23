// What went wrong, or what didn't happen, at the top of a run (D-140). Each line comes from the
// run's own record; nothing is inferred, and "no action" is said only when the ledger is empty.
import { el } from "./dom.js";

// `run`: GET /v1/runs/{id}; `evidence`: the run's evidence store
export function banners(run, evidence) {
  const lines = [];
  const reason = run.terminal_reason ? `: ${run.terminal_reason}` : "";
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
  const ended = ["completed", "escalated", "failed", "cancelled"].includes(run.status);
  if (ended && !run.actions.length) lines.push(["no-action", "No action was executed: the action ledger is empty."]);
  return lines.map(([kind, text]) => el("p", { class: `banner b-${kind}`, "data-banner": kind }, text));
}
