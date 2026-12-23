// A finished run's report (report §16.1 screen 4): the cause and its verdict, a checklist of
// the evidence it cites, the actions and how they ended, the recovery checks, and memory.
import { change } from "./approvals.js";
import { pointsChart } from "./charts.js";
import { chip, el, fill } from "./dom.js";

const ENDED = ["completed", "escalated", "failed", "cancelled"];

// `run`: GET /v1/runs/{id}; `verdicts`: the Verifier's latest per service/fault; `evidence`:
// the run's evidence store; `log`: its events, in order
export function drawReport(box, run, verdicts, evidence, log) {
  if (!run || !ENDED.includes(run.status)) {
    fill(box, el("h2", {}, "Report"), el("p", { class: "muted" }, "The report comes when the run ends."));
    return;
  }
  const diagnosis = run.diagnosis || { hypotheses: [] };
  const top = (diagnosis.hypotheses || [])[0];
  const stored = new Map(evidence.map((e) => [e.id, e]));
  const cited = [...new Set((diagnosis.hypotheses || []).flatMap((h) => h.evidence_ids || []))];
  const verdict = top ? verdicts.get(`${top.service}/${top.fault_class}`) : null;
  const samples = log.filter((e) => e.kind === "recovery.sampled").map((e) => e.data.payload);
  const checked = log.filter((e) => e.kind === "recovery.checked").map((e) => e.data.payload);
  const memory = log.filter((e) => e.kind.startsWith("memory."));

  fill(box, el("h2", {}, "Report"),
    el("h3", {}, "Cause"),
    top
      ? el("div", { class: "cause" },
          el("div", { class: "change" }, `${top.service} · ${top.fault_class}`),
          el("div", {}, chip(diagnosis.status || run.status), " ",
            el("span", { class: `chip v-${verdict || "none"}`, "data-verdict": verdict || "none" },
              verdict ? `Verifier: ${verdict}` : "not checked by a Verifier"), " ",
            el("span", { class: "muted" }, `${Math.round(top.confidence * 100)}% confidence`)),
          top.summary ? el("p", {}, top.summary) : null)
      : el("p", { class: "muted" }, `No cause was named (${run.terminal_reason || run.status}).`),

    el("h3", {}, `Evidence cited (${cited.length})`),
    cited.length
      ? el("ul", { class: "checklist" }, ...cited.map((id) => {
          const found = stored.get(id);
          return el("li", { class: found ? "ok" : "missing", "data-evidence": id, "data-found": String(Boolean(found)) },
            found ? "✓ " : "✗ ", el("code", {}, id), " ",
            found ? found.tool : el("span", { class: "error" }, "not in the evidence store"));
        }))
      : el("p", { class: "muted" }, "The diagnosis cites no evidence."),

    el("h3", {}, "Actions"),
    run.actions.length
      ? el("ul", { class: "checklist" }, ...run.actions.map((a) => el("li", { "data-action": a.id },
          el("code", {}, change(a)), " ", chip(a.status), a.error ? el("span", { class: "error" }, ` ${a.error}`) : null)))
      : el("p", { class: "muted" }, "Nothing was changed."),

    el("h3", {}, "Recovery"),
    samples.length
      ? el("div", { class: "recovery" },
          pointsChart(samples.map((s) => ({ t: Number(s.check), v: s.firing ? 1 : 0, bad: Boolean(s.firing) })),
            { label: "each check: up = the alert still firing" }),
          el("p", {}, checked.length
            ? (checked[checked.length - 1].recovered ? "Recovered: the alert stopped firing." : "Not recovered: the alert kept firing.")
            : `${samples.length} checks so far.`))
      : el("p", { class: "muted" }, "No recovery checks."),

    el("h3", {}, "Memory"),
    memory.length
      ? el("ul", { class: "checklist" }, ...memory.map((e) => {
          const p = e.data.payload || {};
          if (e.kind === "memory.written") return el("li", { "data-memory": "written" }, `Episode `, el("code", {}, p.episode_id), ` written (${p.kind}).`);
          if (e.kind === "memory.skipped") return el("li", { "data-memory": "skipped" }, `Not remembered: ${p.reason}.`);
          return el("li", { class: "error", "data-memory": "failed" }, `Memory failed: ${p.error}`);
        }))
      : el("p", { class: "muted" }, "Nothing was recorded about memory for this run."));
}
