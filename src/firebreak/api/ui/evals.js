// The eval dashboard (report §16.1 screen 5): per suite, a scenario × report matrix of AC@1,
// AC@1 per agent over time, and tokens against accuracy. Read from the committed reports.
import { el, fill, svg } from "./dom.js";

const pct = (v) => (v === null || v === undefined ? "" : `${Math.round(v * 100)}%`);

// Dots on two axes; an agent keeps one colour across both charts of a suite
function scatter(points, agents, { x, xLabel, logX = false }) {
  if (!points.length) return el("p", { class: "muted" }, "No points.");
  const W = 460, H = 200, L = 40, R = 12, T = 10, B = 30;
  const xs = points.map((p) => (logX ? Math.log10(Math.max(p.x, 1)) : p.x));
  const x0 = Math.min(...xs), x1 = Math.max(...xs);
  const px = (v) => L + ((((logX ? Math.log10(Math.max(v, 1)) : v)) - x0) / ((x1 - x0) || 1)) * (W - L - R);
  const py = (v) => T + (1 - v) * (H - T - B);
  return el("figure", { class: "figure" },
    svg("svg", { viewBox: `0 0 ${W} ${H}`, width: W, class: "chart scatter", role: "img", "aria-label": xLabel },
      ...[0, 0.5, 1].map((v) => svg("g", {},
        svg("line", { x1: L, x2: W - R, y1: py(v), y2: py(v), class: "grid" }),
        svg("text", { x: L - 6, y: py(v) + 4, "text-anchor": "end", class: "axis" }, pct(v)))),
      ...points.map((p) => svg("circle", {
        cx: px(p.x), cy: py(p.y), r: 4, class: `dot g${agents.indexOf(p.agent) % 8}`,
        "data-agent": p.agent, "data-y": p.y, "data-report": p.report,
      }, svg("title", {}, `${p.agent} · ${p.report}: AC@1 ${pct(p.y)}, ${x(p.x)}`))),
      svg("text", { x: W - R, y: H - 6, "text-anchor": "end", class: "axis" }, xLabel)),
    el("figcaption", { class: "legend" }, ...agents.map((a, i) =>
      points.some((p) => p.agent === a) ? el("span", { class: `key g${i % 8}` }, a) : null)));
}

export function drawEvals(box, reports, suite, onOpen) {
  const suites = [...new Set(reports.filter((r) => r.suite).map((r) => r.suite))].sort();
  const chosen = suite && suites.includes(suite) ? suite : suites[0];
  const ofSuite = reports.filter((r) => r.suite === chosen && r.kind !== "other");
  // A comparison repeats the numbers of the reports it compares: one row per agent per sweep
  const seen = new Set();
  const columns = ofSuite.flatMap((r) => r.agents.map((a) => ({ report: r, agent: a })))
    .filter((c) => {
      const key = `${c.report.when || c.report.name}|${c.agent}`;
      return seen.has(key) ? false : seen.add(key);
    });
  const scenarios = [...new Set(ofSuite.flatMap((r) => Object.keys(r.per_scenario)))].sort();
  const agents = [...new Set(columns.map((c) => c.agent))];
  const trend = columns.filter((c) => c.report.overall["AC@1"] && c.report.when)
    .map((c) => ({ agent: c.agent, report: c.report.name, x: Date.parse(c.report.when.replace(" UTC", "Z").replace(" ", "T")), y: c.report.overall["AC@1"][c.agent] }))
    .filter((p) => !Number.isNaN(p.x) && p.y !== undefined);
  const cost = columns.filter((c) => c.report.overall["AC@1"] && c.report.tokens_p50[c.agent])
    .map((c) => ({ agent: c.agent, report: c.report.name, x: c.report.tokens_p50[c.agent], y: c.report.overall["AC@1"][c.agent] }))
    .filter((p) => p.y !== undefined);

  fill(box, el("h2", { class: "page-title" }, "Evals"),
    el("nav", { class: "tabs" }, ...suites.map((s) => el("a", {
      href: `#/evals/${encodeURIComponent(s)}`, class: s === chosen ? "on" : "", "data-suite": s,
    }, s))),
    el("section", {}, el("h2", {}, `${chosen}: AC@1 per scenario, one row per agent per report`),
      el("div", { class: "scroll" }, el("table", { class: "data matrix" },
        el("thead", {}, el("tr", {}, el("th", {}, "report"), el("th", {}, "agent"),
          ...scenarios.map((s) => el("th", { title: s }, s)))),
        el("tbody", {}, ...columns.map((c) => el("tr", { "data-report": c.report.name, "data-agent": c.agent },
          el("td", {}, el("button", { class: "linkish", title: c.report.title, onclick: () => onOpen(c.report.name) },
            (c.report.when || c.report.name).slice(0, 16))),
          el("td", {}, c.agent),
          ...scenarios.map((s) => {
            const v = (c.report.per_scenario[s] || {})[c.agent];
            return el("td", { class: v === undefined ? "na" : v >= 0.999 ? "hit" : v <= 0.001 ? "miss" : "part",
              "data-scenario": s }, v === undefined ? "–" : pct(v));
          }))))))),
    el("div", { class: "grid" },
      el("section", {}, el("h2", {}, "AC@1 over time"),
        scatter(trend, agents, { x: (t) => new Date(t).toISOString().slice(0, 10), xLabel: "report date" })),
      el("section", {}, el("h2", {}, "Tokens per run (p50) against AC@1"),
        scatter(cost, agents, { x: (t) => `${t.toLocaleString()} tokens`, xLabel: "tokens per run (log)", logX: true }))),
    el("section", { id: "eval-reports" }, el("h2", {}, `Reports (${reports.length})`),
      ...reports.map((r) => el("div", {}, el("button", { class: "linkish", "data-name": r.name, onclick: () => onOpen(r.name) }, r.name),
        el("span", { class: "muted" }, ` ${r.title}`)))),
    el("pre", { id: "eval-markdown", hidden: "" }));
  return chosen;
}
