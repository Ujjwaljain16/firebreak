// The page: a runs list and one run's detail, routed by the URL's hash (`#/runs/<id>`).
import { api, session, signIn, signedIn, whenSignedOut } from "./api.js";
import { el, skeleton } from "./dom.js";
import { showEvals, showInbox, showLanding } from "./pages.js";
import { leaveRun, openRun, showTab } from "./run.js";
import { filterBar, refreshRuns } from "./runs.js";

const app = document.getElementById("app");

function render() {
  app.replaceChildren();
  if (!signedIn()) {
    const input = el("input", { type: "password", placeholder: "API token (FIREBREAK_API_TOKEN)" });
    const form = el("form", { onsubmit: (e) => {
      e.preventDefault();
      const value = input.value.trim();
      if (!value) return;
      signIn(value);
      render();
    } }, el("p", {}, "Firebreak's API is local-only and asks for its token."),
       el("div", { class: "actions-row" }, input, el("button", { class: "primary" }, "Open")));
    app.append(el("section", { id: "login" }, el("h2", {}, "Sign in"), form));
    return;
  }
  app.append(el("main", {}, el("div", { id: "side", role: "region", "aria-label": "Runs" }, filterBar(), el("div", { id: "runs", "aria-busy": "true" }, skeleton(4))), el("div", { id: "detail", tabindex: "-1" },
    el("p", { class: "empty" }, "Pick a run on the left."))));
  // Without knowing the role, the page still reads; it just offers no decisions
  api("/v1/me").catch(() => ({ role: "unknown", may_decide: false }))
    .then((found) => { session.me = found; route(); });
}

function markPage() {
  const landing = ["", "#/", "#/overview", "#/demo"].includes(location.hash);
  // On a narrow screen the run list only shows on the pages that are lists themselves
  document.querySelector("main")?.classList.toggle("detail-only", !landing);
  for (const a of document.querySelectorAll("nav.top a")) {
    const here = a.getAttribute("href") === location.hash || (a.getAttribute("href") === "#/overview" && ["", "#/"].includes(location.hash));
    if (here) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
}

function route() {
  if (!signedIn() || !document.getElementById("detail") || !session.me) return;
  markPage();
  refreshRuns();
  const here = location.hash;
  const evals = here.match(/^#\/evals(?:\/([^/]+))?$/);
  const landing = ["", "#/", "#/overview", "#/demo"].includes(here);
  if (evals || landing || here === "#/approvals") {
    leaveRun();
    if (evals) showEvals(evals[1] ? decodeURIComponent(evals[1]) : null);
    else if (landing) showLanding(here === "#/demo");
    else showInbox();
    return;
  }
  const match = here.match(/^#\/runs\/([^/?]+)(\/graph|\/report)?(?:\?replay=(\d+))?$/);
  if (match) openRun(decodeURIComponent(match[1]), match[3] ? Number(match[3]) : null);
  showTab(match && match[2] ? match[2].slice(1) : "cockpit");
}

// Keyboard: "/" searches, "j" and "k" move through the runs. Nothing here acts on a run.
document.addEventListener("keydown", (e) => {
  if (e.ctrlKey || e.metaKey || e.altKey || /^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) return;
  if (e.key === "/") {
    const box = document.querySelector('[data-filter="text"]');
    if (box) { e.preventDefault(); box.focus(); }
  } else if (e.key === "j" || e.key === "k") {
    const rows = [...document.querySelectorAll("#runs a.run")];
    if (!rows.length) return;
    const at = rows.indexOf(document.activeElement);
    const next = e.key === "j" ? Math.min(at + 1, rows.length - 1) : Math.max(at - 1, 0);
    rows[next].focus();
  }
});

whenSignedOut(render);
window.addEventListener("hashchange", route);
render();
setInterval(refreshRuns, 4000);
