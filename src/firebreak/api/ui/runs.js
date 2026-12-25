// The run list on the left: its filters, and the count of approvals waiting.
import { api, signedIn } from "./api.js";
import { ago, chip, el } from "./dom.js";
import { ACTIVE } from "./overview.js";

let allRuns = []; // the list as GET /v1/runs last gave it
let opened = null; // the run open beside the list
const filter = { text: "", status: "", agent: "" };

export function markOpened(id) { opened = id; }

export function filterBar() {
  const text = el("input", { type: "text", placeholder: "search runs", "data-filter": "text", oninput: () => { filter.text = text.value.trim().toLowerCase(); drawRuns(); } });
  const status = el("select", { "data-filter": "status", onchange: () => { filter.status = status.value; drawRuns(); } },
    ...[["", "any status"], ["needs-you", "needs you"], ["active", "active"], ["completed", "completed"], ["escalated", "escalated"], ["failed", "failed"]]
      .map(([value, name]) => el("option", { value }, name)));
  const agent = el("select", { "data-filter": "agent", onchange: () => { filter.agent = agent.value; drawRuns(); } },
    ...[["", "any agent"], ["single-agent", "single agent"], ["multi-agent", "team"], ["adaptive", "adaptive"], ["heuristic", "heuristic"], ["graph-walk", "graph walk"]]
      .map(([value, name]) => el("option", { value }, name)));
  return el("div", { id: "filters" }, text, status, agent);
}

function keep(run) {
  if (filter.agent && run.agent !== filter.agent) return false;
  if (filter.status === "needs-you" && !run.approval_pending) return false;
  if (filter.status === "active" && !ACTIVE.includes(run.status)) return false;
  if (filter.status && !["needs-you", "active"].includes(filter.status) && run.status !== filter.status) return false;
  return !filter.text || `${run.alertname || ""} ${run.service || ""} ${run.id}`.toLowerCase().includes(filter.text);
}

function drawRuns() {
  const list = document.getElementById("runs");
  if (!list) return;
  list.removeAttribute("aria-busy");
  const shown = allRuns.filter(keep);
  // The list is refreshed every few seconds: keep the reader's place and focus through it
  const focused = document.activeElement && document.activeElement.closest("#runs") ? document.activeElement.dataset.run : null;
  const place = list.parentElement.scrollTop;
  list.replaceChildren(...shown.map((run) => el("a", {
    class: `run${run.id === opened ? " selected" : ""}`, "data-run": run.id,
    href: `#/runs/${encodeURIComponent(run.id)}`,
  },
    el("div", { class: "top" },
      el("span", { class: "name" }, run.alertname || run.id),
      run.approval_pending ? el("span", { class: "chip badge" }, "needs you") : chip(run.status)),
    el("div", { class: "meta" },
      run.severity ? el("span", { class: `chip sev sev-${run.severity}` }, run.severity) : null,
      ` ${run.service || "?"} · ${run.agent} · ${ago(run.created_at)}`,
      run.top ? ` · ${run.top.service} / ${run.top.fault_class}` : ""),
  )));
  if (!allRuns.length) list.append(el("p", { class: "muted pad" }, "No runs yet."));
  else if (!shown.length) list.append(el("p", { class: "muted pad" }, "No run matches the filter."));
  list.parentElement.scrollTop = place;
  if (focused) list.querySelector(`[data-run="${CSS.escape(focused)}"]`)?.focus();
}

async function refreshCount() {
  const link = document.getElementById("inbox-link");
  try {
    const { approvals } = await api("/v1/approvals?status=pending");
    link.textContent = `Approvals (${approvals.length})`;
    link.classList.toggle("waiting", approvals.length > 0);
  } catch { /* the runs list shows the error */ }
}

export async function refreshRuns() {
  if (!signedIn()) return;
  refreshCount();
  const list = document.getElementById("runs");
  if (!list) return;
  try {
    ({ runs: allRuns } = await api("/v1/runs?limit=60"));
    drawRuns();
  } catch (err) {
    list.replaceChildren(el("p", { class: "error pad" }, String(err.message)));
  }
}
