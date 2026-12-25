// The pages that aren't one run: the overview, the demo, the eval reports and the approvals.
import { api, session } from "./api.js";
import { drawInbox } from "./approvals.js";
import { drawDemo } from "./demo.js";
import { el, skeleton } from "./dom.js";
import { drawEvals } from "./evals.js";
import { drawOverview } from "./overview.js";
import { refreshRuns } from "./runs.js";

export async function showLanding(demo) {
  const detail = document.getElementById("detail");
  const asked = location.hash;
  detail.replaceChildren(skeleton(5));
  try {
    const [{ approvals }, { runs }] = await Promise.all([api("/v1/approvals?status=pending"), api("/v1/runs?limit=60")]);
    // The person may have moved on while the requests ran
    const here = location.hash === "#/demo" ? "demo" : ["", "#/", "#/overview"].includes(location.hash) ? "overview" : null;
    if (here !== (demo ? "demo" : "overview")) return;
    if (demo) drawDemo(detail, runs); else drawOverview(detail, approvals, runs);
  } catch (err) {
    if (location.hash === asked) detail.replaceChildren(el("p", { class: "error" }, String(err.message)));
  }
}

export async function showEvals(suite) {
  const detail = document.getElementById("detail");
  const asked = location.hash;
  try {
    const { reports } = await api("/v1/evals/reports");
    if (location.hash !== asked) return;
    drawEvals(detail, reports, suite, async (name) => {
      let text;
      try {
        text = (await api(`/v1/evals/reports/${encodeURIComponent(name)}`)).markdown;
      } catch (err) {
        text = `Could not load ${name}: ${err.message}`;
      }
      const pre = document.getElementById("eval-markdown");
      if (!pre) return; // another page by now
      pre.hidden = false;
      pre.textContent = text; // the report as written, shown as text
      pre.scrollIntoView({ block: "nearest" });
    });
  } catch (err) {
    if (location.hash === asked) detail.replaceChildren(el("p", { class: "error" }, String(err.message)));
  }
}

export async function showInbox(notice = null) {
  const detail = document.getElementById("detail");
  try {
    const { approvals } = await api("/v1/approvals?status=pending");
    if (location.hash === "#/approvals") {
      drawInbox(detail, approvals, session.me, (next) => { showInbox(next); refreshRuns(); }, notice);
    }
  } catch (err) {
    if (location.hash === "#/approvals") detail.replaceChildren(el("p", { class: "error" }, String(err.message)));
  }
}
