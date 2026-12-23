// Recorded incidents (D-141): the runs that ended with a cause, each opening on its replay.
import { ago, chip, el, fill } from "./dom.js";

export function drawDemo(box, runs) {
  const ended = runs.filter((r) => ["completed", "escalated"].includes(r.status));
  fill(box, el("h2", { class: "page-title" }, "Recorded incidents"),
    el("p", { class: "muted" }, "Finished investigations. Each opens on its own event log, replayed at 16×."),
    ...(ended.length ? [] : [el("p", { class: "muted" }, "No finished run to replay yet.")]),
    ...ended.map((r) => el("section", { class: "demo", "data-run": r.id },
      el("div", { class: "label" }, el("strong", {}, r.alertname || r.id), chip(r.status)),
      el("p", { class: "muted" }, `${r.service || "?"} · ${r.agent} · ${ago(r.created_at)}`),
      el("p", {}, r.top ? `Cause named: ${r.top.service} · ${r.top.fault_class}` : "No cause was named."),
      el("a", { class: "button", href: `#/runs/${encodeURIComponent(r.id)}?replay=16` }, "Replay at 16×"))));
}
