// The incident cockpit's panels (report §16.1): the hypothesis board, the investigators' lanes,
// the evidence panel and the cost meter. Each draws from a `Run` model fed by events.
import { seriesChart } from "./charts.js";
import { clock, el, fill } from "./dom.js";

const SIGNAL = {
  query_metrics: "metrics", list_metrics: "metrics",
  query_logs: "logs",
  search_traces: "traces", get_trace: "traces",
  list_deploys: "deploys",
};

function key(h) { return `${h.service}/${h.fault_class}`; }

// What the cockpit knows about one run, built up from its events in order
export class Run {
  constructor() {
    this.board = new Map(); // service/fault -> {service, fault_class, confidence, summary, gone}
    this.verdicts = new Map(); // service/fault -> status, the Verifier's latest
    this.reasons = new Map(); // service/fault -> the Verifier's reasons for that verdict
    this.lanes = new Map(); // task id -> {signal, started, finished, error, findings}
    this.selectedEvidence = null;
  }

  apply(kind, data) {
    const payload = data.payload || {};
    if (data.node === "investigator" && data.task) {
      const lane = this.lanes.get(data.task) || { signal: null, started: null, finished: null, error: null, findings: [] };
      if (kind === "node.started") lane.started = lane.started || data.at;
      if (kind === "node.finished") {
        lane.finished = data.at;
        lane.error = payload.error || null;
        lane.findings = payload.findings || [];
        if (lane.findings.length) lane.signal = lane.findings[0].signal;
      }
      this.lanes.set(data.task, lane);
    }
    if (payload.hypotheses) this.setBoard(payload.hypotheses);
    for (const v of payload.verdicts || []) {
      this.verdicts.set(key(v), v.status);
      this.reasons.set(key(v), v.reasons || []);
    }
  }

  // The Lead's latest board; a hypothesis it dropped stays, marked as gone
  setBoard(hypotheses) {
    const now = new Set(hypotheses.map(key));
    for (const [k, h] of this.board) if (!now.has(k)) h.gone = true;
    for (const h of hypotheses) {
      const before = this.board.get(key(h)) || {};
      this.board.set(key(h), { ...before, ...h, gone: false });
    }
  }

  status(h) { return this.verdicts.get(key(h)) || (h.gone ? "dropped" : "active"); }
}

const VERDICT = {
  verified: "Verifier: verified", refuted: "Verifier: refuted", insufficient: "Verifier: not enough evidence",
  active: "not yet checked", dropped: "dropped by the Lead",
};

// What a signal an evidence item came from, for the comparison and the lanes
export function signalOf(e) { return SIGNAL[e.tool] || "other"; }

// `ctx`: {evidence, onEvidence}. Verification (the Verifier's ruling) and confidence (the
// model's own estimate, not a probability) are shown apart, and neither stands in for the other.
export function drawBoard(box, run, note, ctx = {}) {
  const evidence = ctx.evidence || [];
  const stored = new Map(evidence.map((e) => [e.id, e]));
  const cards = [...run.board.values()].sort((a, b) =>
    Number(a.gone || run.status(a) === "refuted") - Number(b.gone || run.status(b) === "refuted") || b.confidence - a.confidence);
  fill(box, el("h2", {}, "Hypotheses"),
    ...(cards.length ? [] : [el("p", { class: "muted" }, "Nothing yet.")]),
    ...cards.map((h) => {
      const status = run.status(h);
      const reasons = run.reasons.get(key(h)) || [];
      const cited = h.evidence_ids || [];
      return el("div", { class: `hyp h-${status}`, "data-status": status },
        el("div", { class: "label" },
          el("span", { class: "what" }, `${h.service} · ${h.fault_class}`),
          el("span", { class: `chip v-${status}`, "data-verification": status }, VERDICT[status] || status)),
        el("div", { class: "label" },
          el("span", { class: "muted" }, "model confidence (its own estimate, not a probability)"),
          el("span", { class: "muted", "data-confidence": "" }, `${Math.round(h.confidence * 100)}%`)),
        el("div", { class: "bar", role: "img", "aria-label": `model confidence ${Math.round(h.confidence * 100)}%` },
          el("div", { style: `width:${Math.round(h.confidence * 100)}%` })),
        h.summary ? el("div", { class: "verdict" }, h.summary) : null,
        cited.length
          ? el("div", { class: "cites", "data-supporting": "" }, el("span", { class: "muted" }, "cites"),
              ...cited.map((id) => (ctx.onEvidence && stored.has(id)
                ? el("button", { class: "cite", "data-evidence": id, onclick: () => ctx.onEvidence(id) }, id)
                : el("code", { class: stored.size ? "error" : "" }, id))))
          : null,
        reasons.length
          ? el("ul", { class: "reasons", "data-reasons": "" }, ...reasons.map((r) => el("li", {}, r)))
          : null,
        // Nothing records contradicting evidence on its own; a refutation's reasons are what exists
        status === "refuted" && !reasons.length
          ? el("div", { class: "verdict" }, "Refuted; this run's events carry no reasons for it.") : null);
    }),
    cards.length > 1 ? comparison(cards, run, stored) : null,
    note ? el("p", { class: "muted" }, note) : null);
}

// Side by side: what each hypothesis claims, how sure the model is, what the Verifier said,
// and how much evidence, from how many kinds of signal, stands behind it
function comparison(cards, run, stored) {
  const rows = cards.map((h) => {
    const cited = h.evidence_ids || [];
    const signals = [...new Set(cited.filter((id) => stored.has(id)).map((id) => signalOf(stored.get(id))))];
    return [`${h.service} · ${h.fault_class}`, `${Math.round(h.confidence * 100)}%`,
      VERDICT[run.status(h)] || run.status(h), String(cited.length), signals.join(", ") || "none"];
  });
  return el("details", { class: "compare", "data-compare": "" }, el("summary", {}, "Compare hypotheses"),
    el("table", { class: "data" },
      el("thead", {}, el("tr", {}, ...["hypothesis", "confidence", "Verifier", "evidence", "signals"].map((h) => el("th", {}, h)))),
      el("tbody", {}, ...rows.map((r) => el("tr", {}, ...r.map((c) => el("td", {}, c)))))));
}

export function drawLanes(box, run, onEvidence, evidence = []) {
  const stored = new Map(evidence.map((e) => [e.id, e]));
  const lanes = [...run.lanes.entries()];
  fill(box, el("h2", {}, `Investigations (${lanes.length})`),
    ...(lanes.length ? [] : [el("p", { class: "muted" }, "No investigator has run.")]),
    ...lanes.map(([task, lane]) => el("div", { class: "lane", "data-task": task },
      el("div", { class: "label" },
        el("strong", {}, lane.signal ? `investigator · ${lane.signal}` : "investigator"),
        el("span", { class: "muted" }, lane.started ? clock(lane.started) : "",
          lane.finished ? ` → ${clock(lane.finished)}` : " · running")),
      lane.error ? el("div", { class: "error" }, lane.error) : null,
      ...(lane.finished && !lane.findings.length && !lane.error ? [el("div", { class: "verdict" }, "no findings")] : []),
      ...lane.findings.map((f) => el("div", { class: "finding" },
        el("div", {}, f.claim),
        el("div", { class: "cites" }, ...f.evidence_ids.map((id) =>
          el("button", { class: "cite", "data-evidence": id, onclick: () => onEvidence(id) }, id))))),
      toolCalls(lane, stored))));
}

// The tool calls behind a lane's findings, from the evidence they cite (the store records the
// call, its arguments and how long it took; a call that found nothing citable isn't listed)
function toolCalls(lane, stored) {
  const ids = [...new Set(lane.findings.flatMap((f) => f.evidence_ids))].filter((id) => stored.has(id));
  if (!ids.length) return null;
  return el("details", { class: "calls", "data-calls": "" },
    el("summary", {}, `${ids.length} cited tool call${ids.length === 1 ? "" : "s"}`),
    ...ids.map((id) => {
      const e = stored.get(id);
      return el("div", { class: "call", "data-call": id },
        el("code", {}, e.tool), " ", el("span", { class: "muted" }, `${e.latency_ms} ms`),
        el("pre", { class: "query" }, JSON.stringify(e.args)));
    }));
}

function table(headers, rows) {
  return el("table", { class: "data" },
    el("thead", {}, el("tr", {}, ...headers.map((h) => el("th", {}, h)))),
    el("tbody", {}, ...rows.map((r) => el("tr", {}, ...r.map((c) => el("td", {}, c ?? ""))))));
}

function when(unix) { return typeof unix === "number" ? clock(new Date(unix * 1000).toISOString()) : ""; }

// The stored summary drawn as a chart or a table; anything unknown as its JSON
function rendered(e) {
  const s = e.summary || {};
  if (e.tool === "query_metrics" && Array.isArray(s.series)) return seriesChart(s.series);
  if (e.tool === "query_logs" && Array.isArray(s.templates)) {
    if (!s.templates.length) return el("p", { class: "muted" }, `${s.total_lines ?? 0} lines, no templates`);
    return table(["service", "severity", "count", "new", "template"], s.templates.map((t) =>
      [t.service, t.severity, String(t.count ?? ""), t.new_after_pivot ? "new" : "", t.template]));
  }
  if (e.tool === "search_traces" && Array.isArray(s.traces)) {
    return table(["trace", "root", "ms"], s.traces.map((t) => [t.trace_id, t.root, String(t.duration_ms)]));
  }
  if (e.tool === "get_trace" && Array.isArray(s.slowest_path)) {
    return table(["service", "span", "ms", "self ms", "error"],
      s.slowest_path.map((p) => [p.service, p.name, String(p.duration_ms), String(p.self_ms ?? ""), p.error ? "yes" : ""]));
  }
  if (e.tool === "list_deploys" && Array.isArray(s.deploys)) {
    return table(["at", "service", "from", "to"], s.deploys.map((d) => [when(d.at), d.service, d.previous_version, d.version]));
  }
  return null;
}

// `onSelect(id)` is told which item the person opened, so a reload keeps it open
export function drawEvidence(box, evidence, selected, onSelect) {
  const chosen = evidence.find((e) => e.id === selected);
  const detail = chosen
    ? el("div", { class: "ev-detail", "data-evidence": chosen.id },
        el("div", { class: "label" }, el("code", {}, chosen.id), " ", el("strong", {}, chosen.tool), " ",
          SIGNAL[chosen.tool]
            ? el("span", { class: "chip trust" }, `untrusted: from ${SIGNAL[chosen.tool]}`)
            : el("span", { class: "chip trust" }, "untrusted: from a tool")),
        el("pre", { class: "query" }, JSON.stringify(chosen.args, null, 1)),
        rendered(chosen),
        el("details", {}, el("summary", {}, "stored summary"), el("pre", {}, JSON.stringify(chosen.summary, null, 2))))
    : selected
      ? el("p", { class: "error" }, `${selected} is cited but not in the evidence store`)
      : null;
  fill(box, el("h2", {}, `Evidence (${evidence.length})`),
    ...(evidence.length ? [] : [el("p", { class: "muted" }, "None recorded.")]),
    detail,
    el("div", { class: "ev-list" }, ...evidence.map((e) => el("button", {
      class: `ev${e.id === selected ? " selected" : ""}`, "data-evidence": e.id,
      onclick: () => onSelect(e.id),
    }, el("code", {}, e.id), ` ${e.tool} `, el("span", { class: "chip trust" }, SIGNAL[e.tool] || "tool")))));
}

export function drawCost(box, usage) {
  const total = usage.tokens || 0;
  fill(box, el("h2", {}, "Cost"),
    el("div", { class: "cost-total" }, `${usage.model_calls} model calls · ${total.toLocaleString()} tokens`),
    ...(usage.by_role || []).map((r) => el("div", { class: "cost-row", "data-role": r.role },
      el("div", { class: "label" }, el("span", {}, r.role), el("span", { class: "muted" }, `${r.model_calls} · ${r.tokens.toLocaleString()} tok`)),
      el("div", { class: "bar" }, el("div", { style: `width:${total ? Math.round((r.tokens / total) * 100) : 0}%` })))),
    (usage.by_model || []).length
      ? el("p", { class: "muted" }, usage.by_model.map((m) => `${m.model}: ${m.tokens.toLocaleString()} tok`).join(" · "))
      : null);
}
