// The pages that aren't one run: the overview, the demo, the eval reports and the approvals.
import { api, session } from "./api.js";
import { drawInbox } from "./approvals.js";
import { drawDemo } from "./demo.js";
import { el, skeleton } from "./dom.js";
import { drawEvals } from "./evals.js";
import { drawOverview } from "./overview.js";
import { refreshRuns } from "./runs.js";

let latest = 0;

// Says whether the page asked for now is still the one to draw: the person may have moved on, or
// asked for the same page again, while its requests ran
function asking() {
  const mine = ++latest, asked = location.hash;
  return () => mine === latest && location.hash === asked;
}

export async function showLanding(demo) {
  const detail = document.getElementById("detail");
  const wanted = asking();
  detail.replaceChildren(skeleton(5));
  try {
    const [{ approvals }, { runs }] = await Promise.all([api("/v1/approvals?status=pending"), api("/v1/runs?limit=60")]);
    if (!wanted()) return;
    if (demo) drawDemo(detail, runs); else drawOverview(detail, approvals, runs);
  } catch (err) {
    if (wanted()) detail.replaceChildren(el("p", { class: "error" }, String(err.message)));
  }
}

export async function showEvals(suite) {
  const detail = document.getElementById("detail");
  const wanted = asking();
  try {
    const { reports } = await api("/v1/evals/reports");
    if (!wanted()) return;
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
    if (wanted()) detail.replaceChildren(el("p", { class: "error" }, String(err.message)));
  }
}

export async function showInbox(notice = null) {
  const detail = document.getElementById("detail");
  const wanted = asking();
  try {
    const { approvals } = await api("/v1/approvals?status=pending");
    if (wanted()) {
      drawInbox(detail, approvals, session.me, (next) => { showInbox(next); refreshRuns(); }, notice);
    }
  } catch (err) {
    if (wanted()) detail.replaceChildren(el("p", { class: "error" }, String(err.message)));
  }
}
