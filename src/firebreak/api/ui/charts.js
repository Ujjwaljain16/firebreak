// Charts drawn from stored evidence summaries, as SVG (D-123: no chart library).
import { el, svg } from "./dom.js";

function fmt(v) {
  if (v === null || v === undefined || Number.isNaN(v)) return "?";
  const a = Math.abs(v);
  if (a !== 0 && (a < 0.01 || a >= 10000)) return v.toExponential(2);
  return String(Number(v.toPrecision(3)));
}

// One row per series: its range (min to max) as a line, and the change the summary found as
// a dot before and a dot after. A log scale, since series of one query differ by decades.
export function seriesChart(series) {
  const rows = series.map((s) => {
    const label = Object.entries(s).filter(([, v]) => typeof v === "string").map(([, v]) => v).join(" ") || "series";
    return { label, min: s.min, max: s.max, last: s.last, before: s.change ? s.change.before : null, after: s.change ? s.change.after : null };
  }).filter((r) => typeof r.min === "number" && typeof r.max === "number");
  if (!rows.length) return null;
  const positive = rows.flatMap((r) => [r.min, r.max, r.before, r.after]).filter((v) => typeof v === "number" && v > 0);
  const values = positive.length ? positive : [1];
  // At most six decades: a series near zero shouldn't squash the rest
  const lo = Math.log10(Math.max(Math.min(...values), Math.max(...values) / 1e6) / 1.5);
  const hi = Math.log10(Math.max(...values) * 1.2);
  const span = hi - lo || 1;
  const W = 320, left = 84, right = 8, rowH = 22, top = 6;
  const x = (v) => left + ((Math.log10(Math.max(v, 10 ** lo)) - lo) / span) * (W - left - right);
  const H = top + rows.length * rowH + 18;
  const chart = svg("svg", { viewBox: `0 0 ${W} ${H}`, width: W, class: "chart", role: "img", "aria-label": "series ranges and changes" },
    ...rows.map((r, i) => {
      const y = top + i * rowH + rowH / 2;
      return svg("g", { class: "series", "data-label": r.label, "data-min": r.min, "data-max": r.max,
        "data-before": r.before ?? "", "data-after": r.after ?? "" },
        svg("text", { x: left - 6, y: y + 4, "text-anchor": "end", class: "axis" }, r.label.slice(0, 14)),
        svg("line", { x1: x(r.min), x2: x(r.max), y1: y, y2: y, class: "range" }),
        r.before !== null ? svg("circle", { cx: x(r.before), cy: y, r: 3.5, class: "before" }, svg("title", {}, `before ${fmt(r.before)}`)) : null,
        r.after !== null ? svg("circle", { cx: x(r.after), cy: y, r: 3.5, class: "after" }, svg("title", {}, `after ${fmt(r.after)}`)) : null,
        svg("title", {}, `${r.label}: ${fmt(r.min)} to ${fmt(r.max)}, last ${fmt(r.last)}`));
    }),
    svg("text", { x: left, y: H - 4, class: "axis" }, fmt(10 ** lo)),
    svg("text", { x: W - right, y: H - 4, "text-anchor": "end", class: "axis" }, `${fmt(10 ** hi)} (log)`));
  return el("figure", { class: "figure" }, chart,
    el("figcaption", { class: "muted" }, "line: the series' range · hollow: before the change · filled: after"));
}

// Recovery checks (M10.7) and other small series of (time, value) points
export function pointsChart(points, { label = "", threshold = null } = {}) {
  if (!points.length) return null;
  const W = 320, H = 110, pad = 22;
  const ts = points.map((p) => p.t), vs = points.map((p) => p.v);
  const t0 = Math.min(...ts), t1 = Math.max(...ts) || t0 + 1;
  const v1 = Math.max(...vs, threshold ?? 0) || 1;
  const x = (t) => pad + ((t - t0) / (t1 - t0 || 1)) * (W - 2 * pad);
  const y = (v) => H - pad - (v / v1) * (H - 2 * pad);
  return svg("svg", { viewBox: `0 0 ${W} ${H}`, width: W, class: "chart", role: "img", "aria-label": label },
    threshold !== null ? svg("line", { x1: pad, x2: W - pad, y1: y(threshold), y2: y(threshold), class: "threshold" }) : null,
    svg("polyline", { points: points.map((p) => `${x(p.t)},${y(p.v)}`).join(" "), class: "trace" }),
    ...points.map((p) => svg("circle", { cx: x(p.t), cy: y(p.v), r: 3, class: p.bad ? "bad" : "after", "data-v": p.v },
      svg("title", {}, `${fmt(p.v)}`))),
    svg("text", { x: pad, y: H - 6, class: "axis" }, label));
}
