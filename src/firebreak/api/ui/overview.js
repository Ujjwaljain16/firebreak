// The landing page (D-140): what needs a person first, then what is running, then what ended.
// It draws from what the API returned; a failed request is an error, never an empty page.
import { change } from "./approvals.js";
import { ago, chip, el, fill, until } from "./dom.js";

export const ACTIVE = ["queued", "running", "resumable", "waiting_approval", "waiting_timer"];

export function runRow(run) {
  return el("a", { class: "row", "data-run": run.id, href: `#/runs/${encodeURIComponent(run.id)}` },
    run.severity ? el("span", { class: `chip sev sev-${run.severity}` }, run.severity) : null,
    el("span", { class: "name" }, run.alertname || run.id),
    el("span", { class: "muted" }, `${run.service || "?"} · ${run.agent} · ${ago(run.created_at)}`),
    run.approval_pending ? el("span", { class: "chip badge" }, "needs you") : chip(run.status));
}

export function drawOverview(box, approvals, runs) {
  const active = runs.filter((r) => ACTIVE.includes(r.status));
  const ended = runs.filter((r) => !ACTIVE.includes(r.status)).slice(0, 5);
  fill(box, el("h2", { class: "page-title" }, "Overview"),
    el("section", { id: "action-required" }, el("h2", {}, `Action required (${approvals.length})`),
      ...(approvals.length ? [] : [el("p", { class: "muted" }, "Nothing is waiting for a decision.")]),
      ...approvals.map((a) => el("a", { class: "row", "data-approval": a.id, href: `#/runs/${encodeURIComponent(a.run_id)}` },
        el("span", { class: "name" }, a.alertname || a.run_id),
        el("span", { class: "change" }, change(a.action)),
        el("span", { class: "muted" }, `${a.service || "?"} · ${until(a.expires_at)}`),
        el("span", { class: "chip badge" }, "review")))),
    el("section", { id: "active-runs" }, el("h2", {}, `Active (${active.length})`),
      ...(active.length ? [] : [el("p", { class: "muted" }, "No run is in progress.")]),
      ...active.map(runRow)),
    el("section", { id: "recent-runs" }, el("h2", {}, "Recently ended"),
      ...(ended.length ? [] : [el("p", { class: "muted" }, "No run has ended yet.")]),
      ...ended.map(runRow)));
}
