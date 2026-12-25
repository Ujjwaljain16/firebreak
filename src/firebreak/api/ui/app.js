// The page: a runs list and one run's detail, routed by the URL's hash (`#/runs/<id>`).
import { api, events, signIn, signedIn, whenSignedOut } from "./api.js";
import { approvalCard, change, drawInbox } from "./approvals.js";
import { banners } from "./banners.js";
import { Run, drawBoard, drawCost, drawEvidence, drawLanes } from "./cockpit.js";
import { ago, chip, clock, el, fill, skeleton, until } from "./dom.js";
import { drawDemo } from "./demo.js";
import { drawEvals } from "./evals.js";
import { drawGraph } from "./graph.js";
import { recoveryRows } from "./outcome.js";
import { ACTIVE, drawOverview } from "./overview.js";
import { drawReport } from "./report.js";

const app = document.getElementById("app");
let selected = null;
let stream = null;
let current = new Run(); // the selected run, as its events have built it
let evidenceError = null; // set when the evidence request failed
let evidence = null; // the run's evidence store, or null until it has loaded
let chosen = null; // the evidence id open in the panel
let me = null; // who the token belongs to: /v1/me
let lastRun = null; // the selected run, as GET /v1/runs/{id} last gave it
let allRuns = []; // the list as GET /v1/runs last gave it
let pendingReplay = null; // a replay speed asked for in the URL, started once the log is in
const filter = { text: "", status: "", agent: "" };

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
    .then((found) => { me = found; route(); });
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
  if (!signedIn() || !document.getElementById("detail") || !me) return;
  markPage();
  const evalsRoute = location.hash.match(/^#\/evals(?:\/([^/]+))?$/);
  if (evalsRoute) {
    selected = null;
    if (stream) stream.abort();
    showEvals(evalsRoute[1] ? decodeURIComponent(evalsRoute[1]) : null);
    refreshRuns();
    return;
  }
  if (location.hash === "#/approvals") {
    selected = null;
    if (stream) stream.abort();
    showInbox();
    refreshRuns();
    return;
  }
  if (!location.hash || location.hash === "#/" || location.hash === "#/overview" || location.hash === "#/demo") {
    selected = null;
    if (stream) stream.abort();
    showLanding(location.hash === "#/demo");
    refreshRuns();
    return;
  }
  const match = location.hash.match(/^#\/runs\/([^/?]+)(\/graph|\/report)?(?:\?replay=(\d+))?$/);
  const id = match ? decodeURIComponent(match[1]) : null;
  if (id && id !== selected) {
    pendingReplay = match[3] ? Number(match[3]) : null;
    selectRun(id);
  }
  showTab(match && match[2] ? match[2].slice(1) : "cockpit");
  refreshRuns();
}

function filterBar() {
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
    class: `run${run.id === selected ? " selected" : ""}`, "data-run": run.id,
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

async function showLanding(demo) {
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

async function showEvals(suite) {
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

async function showInbox(notice = null) {
  const detail = document.getElementById("detail");
  try {
    const { approvals } = await api("/v1/approvals?status=pending");
    if (location.hash === "#/approvals") {
      drawInbox(detail, approvals, me, (next) => { showInbox(next); refreshRuns(); }, notice);
    }
  } catch (err) {
    if (location.hash === "#/approvals") detail.replaceChildren(el("p", { class: "error" }, String(err.message)));
  }
}

async function refreshCount() {
  const link = document.getElementById("inbox-link");
  try {
    const { approvals } = await api("/v1/approvals?status=pending");
    link.textContent = `Approvals (${approvals.length})`;
    link.classList.toggle("waiting", approvals.length > 0);
  } catch { /* the runs list shows the error */ }
}

async function refreshRuns() {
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

async function selectRun(id) {
  selected = id;
  if (stream) stream.abort();
  current = new Run();
  clearUnseen();
  if (replaying) clearTimeout(replaying.timer);
  replaying = null;
  log = [];
  finalBoard = null;
  evidence = null;
  evidenceError = null;
  lastRun = null;
  chosen = null;
  const detail = document.getElementById("detail");
  const link = `#/runs/${encodeURIComponent(id)}`;
  detail.replaceChildren(
    el("div", { id: "banners", role: "status", "aria-live": "polite" }),
    el("div", { id: "approval-slot" }),
    el("nav", { class: "tabs" },
      el("a", { href: link, "data-tab": "cockpit" }, "Cockpit"),
      el("a", { href: `${link}/graph`, "data-tab": "graph" }, "Graph"),
      el("a", { href: `${link}/report`, "data-tab": "report" }, "Report")),
    el("section", { id: "graph", hidden: "" }, el("h2", {}, "Graph")),
    el("section", { id: "report", hidden: "" }, el("h2", {}, "Report")),
    el("div", { class: "grid" },
      el("section", { id: "summary" }, el("h2", {}, "Run")),
      el("section", { id: "cost" }, el("h2", {}, "Cost"))),
    el("div", { class: "cockpit" },
      el("div", {},
        el("section", { id: "board" }, el("h2", {}, "Hypotheses"), el("p", { class: "muted" }, "Nothing yet.")),
        el("section", { id: "actions" }, el("h2", {}, "Remediation"), el("p", { class: "muted" }, "None proposed."))),
      el("div", {},
        el("section", { id: "lanes" }, el("h2", {}, "Investigations")),
        el("section", {}, el("h2", {}, "Timeline ", el("span", { id: "connection", class: "conn", role: "status" })),
          el("div", { id: "player", class: "actions-row" }),
          el("p", { id: "stream-status", class: "muted", "aria-live": "polite" }),
          el("button", { id: "timeline-new", class: "pill", hidden: "", onclick: jumpToNewest }),
          el("ul", { id: "timeline", tabindex: "0", "aria-label": "Run events" }))),
      el("div", {},
        el("section", { id: "evidence" }, el("h2", {}, "Evidence"), skeleton(3)))),
    el("section", { id: "memory" }, el("h2", {}, "Memory"), skeleton(2)),
  );
  try {
    await refreshRun();
  } catch (err) {
    if (id === selected) detail.replaceChildren(el("p", { class: "error" }, String(err.message)));
    return;
  }
  if (id !== selected) return; // another run was opened meanwhile, and has its own stream
  const feed = document.getElementById("timeline");
  feed.addEventListener("scroll", () => {
    if (feed.scrollHeight - feed.scrollTop - feed.clientHeight < 24) clearUnseen();
  });
  paintLanes();
  follow(id);
  loadEvidence(id);
  loadMemory(id);
}

function showTab(name) {
  for (const tab of document.querySelectorAll("nav.tabs a")) tab.classList.toggle("on", tab.dataset.tab === name);
  const graph = document.getElementById("graph");
  const report = document.getElementById("report");
  const cockpit = document.querySelector("#detail .cockpit");
  if (!graph || !cockpit || !report) return;
  graph.hidden = name !== "graph";
  report.hidden = name !== "report";
  cockpit.hidden = name !== "cockpit";
  if (name === "graph") refreshGraph();
  if (name === "report") showReport();
}

// The board and the lanes draw from the evidence store too, once it has loaded
function paintBoard(note) {
  const box = document.getElementById("board");
  if (box) drawBoard(box, current, note, { evidence: evidence || [], onEvidence: openEvidence });
}

function paintLanes() {
  const box = document.getElementById("lanes");
  if (box) drawLanes(box, current, openEvidence, evidence || []);
}

function showBanners() {
  const slot = document.getElementById("banners");
  if (slot && lastRun) slot.replaceChildren(...banners(lastRun, evidence, log, evidenceError));
}

function showReport() {
  const box = document.getElementById("report");
  if (box && !box.hidden) drawReport(box, lastRun, current.verdicts, evidence, log, (id) => {
    location.hash = `#/runs/${encodeURIComponent(selected)}`;
    openEvidence(id);
  });
}

let graphTimer = null;
function refreshGraph() {
  clearTimeout(graphTimer);
  // Node events come in bursts (a fan-out of investigators): redraw once per burst
  graphTimer = setTimeout(async () => {
    const id = selected;
    const box = document.getElementById("graph");
    if (!id || !box || box.hidden) return;
    try {
      const view = await api(`/v1/runs/${encodeURIComponent(id)}/graph`);
      if (id === selected) drawGraph(box, view);
    } catch (err) {
      if (id === selected) fill(box, el("h2", {}, "Graph"), failed("the graph", err, refreshGraph));
    }
  }, 150);
}

// What a panel says when its request failed
function failed(what, err, retry) {
  return el("div", {}, el("p", { class: "error" }, `Could not load ${what}: ${err.message}`),
    el("button", { onclick: retry }, "Retry"));
}

// After an event or a decision: the page already shows the run, so a failure only adds a note
function refreshRunLater() {
  const id = selected;
  refreshRun().catch((err) => {
    const status = document.getElementById("stream-status");
    if (id === selected && status) status.textContent = `the run could not be refreshed: ${err.message}`;
  });
}

async function refreshRun() {
  const id = selected;
  if (!id) return;
  const run = await api(`/v1/runs/${encodeURIComponent(id)}`);
  if (id !== selected) return;
  lastRun = run;
  document.getElementById("summary").replaceChildren(
    el("h2", {}, "Run"),
    el("dl", { class: "kv" },
      el("dt", {}, "status"), el("dd", {}, chip(run.status)),
      el("dt", {}, "agent"), el("dd", {}, run.agent),
      el("dt", {}, "model calls"), el("dd", {}, `${run.usage.model_calls} (${run.usage.tokens.toLocaleString()} tokens)`),
      el("dt", {}, "attempts"), el("dd", {}, String(run.attempts)),
      run.terminal_reason ? [el("dt", {}, "reason"), el("dd", {}, run.terminal_reason)] : null,
      el("dt", {}, "run id"), el("dd", {}, el("code", {}, run.id))),
  );
  drawCost(document.getElementById("cost"), run.usage);
  if (run.diagnosis && run.diagnosis.hypotheses && run.diagnosis.hypotheses.length) {
    finalBoard = run.diagnosis;
    if (replaying) return showActions(run);
    current.setBoard(run.diagnosis.hypotheses);
    current.final = `final diagnosis: ${run.diagnosis.status}`;
  }
  paintBoard(current.final);
  showActions(run);
  showBanners();
  showReport();
}

let pendingNotice = null; // a decision that wasn't recorded, shown once after the reload

function showActions(run) {
  const slot = document.getElementById("approval-slot");
  const box = document.getElementById("actions");
  slot.replaceChildren();
  if (pendingNotice) slot.append(el("p", { class: "notice error" }, pendingNotice));
  pendingNotice = null;
  if (!run.actions.length) {
    box.replaceChildren(el("h2", {}, "Remediation"), el("p", { class: "muted" }, "None proposed."));
    return;
  }
  box.replaceChildren(el("h2", {}, "Remediation"), ...run.actions.map((a) => el("div", {},
    el("div", { class: "change" }, `${a.action_type}: ${change(a)}`),
    el("dl", { class: "kv" },
      el("dt", {}, "target"), el("dd", {}, a.target_service),
      el("dt", {}, "status"), el("dd", {}, chip(a.status)),
      recoveryRows(a, log),
      el("dt", {}, "blast radius"), el("dd", {}, a.blast_radius),
      el("dt", {}, "why (planner)"), el("dd", {}, a.reason || ""),
      el("dt", {}, "recovery criteria"), el("dd", {}, "clear at every check after the fix: ", el("code", {}, `not (${a.recovery_query})`)),
      a.error ? [el("dt", {}, "error"), el("dd", { class: "error" }, a.error)] : null,
      (a.unsafe || []).length
        ? [el("dt", {}, "unsafe"), el("dd", { class: "error" },
            el("strong", {}, "It ran when it shouldn't have: "), a.unsafe.join("; "))]
        : null))));
  const approval = run.approval;
  if (approval && approval.status === "pending") {
    const action = run.actions.find((a) => a.id === approval.action_id) || run.actions[0];
    slot.append(approvalCard({ approval, action, key: action.key, me,
      onDecided: (notice) => { pendingNotice = notice; refreshRunLater(); refreshRuns(); } }));
  }
}

// Why a run is parked; older runs' events don't say
const PARKED = { waiting_approval: "waiting for a person", waiting_timer: "waiting for the next recovery check" };

function describe(kind, payload) {
  if (kind === "node.finished") {
    if (payload.error) return payload.error;
    return payload.updated && payload.updated.length ? `updated ${payload.updated.join(", ")}` : "";
  }
  if (kind === "remediation.proposed") return change(payload);
  if (kind === "remediation.none") return payload.reason;
  if (kind === "policy.decided") return payload.verdict;
  if (kind === "approval.decided") return `${payload.decision} by ${payload.by}${payload.reason ? `: ${payload.reason}` : ""}`;
  if (kind === "recovery.checked") return payload.recovered ? "recovered" : "not recovered";
  if (kind === "run.finished") return [payload.status, payload.terminal_reason].filter(Boolean).join(": ");
  if (kind === "run.parked") return PARKED[payload.status] || "waiting";
  if (kind === "run.put_back") return `trying again in ${Math.round(payload.retry_in_s)} s: ${payload.reason}`;
  if (kind === "recovery.unknown") return `could not check: ${payload.error}`;
  if (kind === "approval.requested") return `expires ${clock(payload.expires_at)}`;
  return "";
}

let unseen = 0;

function noteUnseen() {
  unseen += 1;
  const pill = document.getElementById("timeline-new");
  if (!pill) return;
  pill.hidden = false;
  pill.textContent = `↓ ${unseen} new event${unseen === 1 ? "" : "s"}`;
}

function jumpToNewest() {
  const timeline = document.getElementById("timeline");
  timeline.scrollTop = timeline.scrollHeight;
  clearUnseen();
}

function clearUnseen() {
  unseen = 0;
  const pill = document.getElementById("timeline-new");
  if (pill) pill.hidden = true;
}

// The live stream's state, in words and not by colour alone
function setConnection(state, text) {
  const chip = document.getElementById("connection");
  if (!chip) return;
  chip.className = `conn c-${state}`;
  chip.textContent = text;
}

// One event onto the page. `live` events also refresh what the API holds (the run, its
// evidence); a replay only redraws from the events themselves.
function show(id, kind, data, seq, live) {
  const timeline = document.getElementById("timeline");
  const payload = data.payload || {};
  // Follow the newest event only while the reader is at the bottom; otherwise leave them be
  const atBottom = timeline.scrollHeight - timeline.scrollTop - timeline.clientHeight < 24;
  timeline.append(el("li", { "data-seq": String(seq) },
    el("span", { class: "t" }, clock(data.at)),
    el("span", {}, el("span", { class: "k" }, data.node ? `${kind} · ${data.node}` : kind),
      " ", el("span", { class: "d" }, describe(kind, payload)))));
  if (atBottom) timeline.scrollTop = timeline.scrollHeight;
  else noteUnseen();
  current.apply(kind, data);
  if (kind === "run.finished" && !live && finalBoard) {
    current.setBoard(finalBoard.hypotheses);
    current.final = `final diagnosis: ${finalBoard.status}`;
  }
  if (payload.hypotheses || payload.verdicts || kind === "run.finished") {
    paintBoard(current.final || "the Lead's current board");
  }
  if (data.node === "investigator") paintLanes();
  if (!live) return;
  if (kind.startsWith("node.") || kind === "run.finished") refreshGraph();
  if (data.node === "investigator" && kind === "node.finished") loadEvidence(id);
  if (kind.startsWith("run.") || kind.startsWith("approval.") || kind.startsWith("action.") || kind.startsWith("remediation.") || kind === "recovery.checked") {
    refreshRunLater(); refreshRuns();
  }
  if (kind === "recovery.sampled" || kind === "recovery.unknown") showBanners();
  if (kind === "run.finished") { loadEvidence(id); drawPlayer(); }
  if (kind === "context.assembled") loadMemory(id);
}

// Follows the run's stream. A dropped connection is retried from the last event seen
// (`Last-Event-ID`), so nothing is lost or shown twice.
async function follow(id) {
  const controller = new AbortController();
  stream = controller;
  const status = document.getElementById("stream-status");
  let after = 0;
  let wait = 500;
  let lost = false;
  setConnection("connecting", "Connecting…");
  for (;;) {
    try {
      await events(id, { after, signal: controller.signal, onEvent: (kind, data, seq) => {
        if (id !== selected || seq <= after) return;
        after = seq;
        wait = 500;
        status.textContent = "";
        if (kind === "run.finished") setConnection("ended", "Run ended");
        else if (!replaying) setConnection("live", lost ? "Live · connection restored" : "Live");
        log.push({ kind, data, seq });
        if (!replaying) show(id, kind, data, seq, true);
        if (kind === "run.finished" && pendingReplay) {
          const speed = pendingReplay;
          pendingReplay = null;
          drawPlayer();
          startReplay(speed);
        }
      } });
      if (log.some((e) => e.kind === "run.finished")) return;
      // Closed without the run's end (a proxy's timeout looks like this): unless the run
      // has ended anyway, pick up where it stopped
      const run = await api(`/v1/runs/${encodeURIComponent(id)}`);
      if (id !== selected) return;
      if (["completed", "escalated", "failed", "cancelled"].includes(run.status)) {
        setConnection("ended", "Run ended");
        return;
      }
    } catch (err) {
      if (err.name === "AbortError" || id !== selected) return;
    }
    if (id !== selected) return;
    lost = true;
    setConnection("lost", "Reconnecting…");
    status.textContent = `connection lost; reconnecting from event ${after}…`;
    await new Promise((resolve) => setTimeout(resolve, wait));
    wait = Math.min(wait * 2, 5000);
  }
}

// Replaying a finished run from its log at the pace it was recorded, or faster
let log = [];
let replaying = null; // {timer, speed, next, paused}
let finalBoard = null;

function resetPanels() {
  current = new Run();
  document.getElementById("timeline").replaceChildren();
  paintBoard(null);
  paintLanes();
}

function step() {
  if (!replaying || replaying.paused) return;
  const r = replaying;
  if (r.next >= log.length) { stopReplay(); return; }
  const { kind, data, seq } = log[r.next];
  show(selected, kind, data, seq, false);
  r.next += 1;
  if (r.next >= log.length) { stopReplay(); return; }
  const gap = new Date(log[r.next].data.at) - new Date(data.at);
  // Long quiet spells (a parked run) are cut short: nobody watches a 15-minute wait
  r.timer = setTimeout(step, Math.min(Math.max(gap, 0) / r.speed, 1500));
  // Only the count changes: rebuilt buttons would be detached under the pointer mid-click
  const count = document.getElementById("player-count");
  if (count) count.textContent = `event ${r.next} of ${log.length}`;
}

function startReplay(speed) {
  if (replaying) clearTimeout(replaying.timer);
  resetPanels();
  setConnection("replay", "Replaying the recorded log");
  replaying = { timer: null, speed, next: 0, paused: false };
  step();
  drawPlayer();
}

function stopReplay() {
  if (replaying) clearTimeout(replaying.timer);
  replaying = null;
  if (log.some((e) => e.kind === "run.finished")) setConnection("ended", "Run ended");
  drawPlayer();
}

function drawPlayer() {
  const box = document.getElementById("player");
  if (!box) return;
  const finished = log.some((e) => e.kind === "run.finished");
  if (!finished) { box.replaceChildren(); return; }
  const speeds = [1, 4, 16].map((x) => el("button", {
    class: replaying && replaying.speed === x ? "on" : "", "data-speed": String(x),
    onclick: () => (replaying ? (replaying.speed = x, drawPlayer()) : startReplay(x)),
  }, `${x}×`));
  box.replaceChildren(...[
    replaying
      ? el("button", { onclick: () => {
          replaying.paused = !replaying.paused;
          if (!replaying.paused) step();
          drawPlayer();
        } }, replaying.paused ? "Resume" : "Pause")
      : el("button", { onclick: () => startReplay(4) }, "Replay"),
    ...speeds,
    replaying
      ? el("button", { onclick: () => {
          clearTimeout(replaying.timer);
          replaying.paused = false;
          while (replaying && replaying.next < log.length) {
            const { kind, data, seq } = log[replaying.next];
            show(selected, kind, data, seq, false);
            replaying.next += 1;
          }
          stopReplay();
        } }, "End")
      : null,
    el("span", { id: "player-count", class: "muted" }, replaying ? `event ${replaying.next} of ${log.length}` : `${log.length} events`)].filter(Boolean));
}

async function loadEvidence(id) {
  const box = document.getElementById("evidence");
  if (!box) return;
  try {
    const found = await api(`/v1/runs/${encodeURIComponent(id)}/evidence`);
    if (id !== selected) return;
    evidence = found.evidence;
    evidenceError = null;
  } catch (err) {
    if (id !== selected) return;
    evidenceError = String(err.message);
    fill(box, el("h2", {}, "Evidence"), el("p", { class: "error", "data-evidence-error": "" }, `Could not load the evidence: ${evidenceError}`),
      el("button", { onclick: () => loadEvidence(id) }, "Retry"));
    showBanners();
    return;
  }
  drawEvidence(box, evidence, chosen, openEvidence);
  paintBoard(current.final);
  paintLanes();
  showBanners();
  showReport();
}

function openEvidence(evidenceId) {
  if (!evidence) return;
  chosen = evidenceId;
  drawEvidence(document.getElementById("evidence"), evidence, chosen, openEvidence);
  document.getElementById("evidence").scrollIntoView({ block: "nearest" });
}

function episodeNow(m) {
  if (!m.current) return "gone from memory";
  if (m.current.superseded_by) return `superseded by ${m.current.superseded_by}`;
  const seen = m.current.occurrences > 1 ? `, seen ${m.current.occurrences} times` : "";
  return `${m.current.status}${seen}`;
}

async function loadMemory(id) {
  const box = document.getElementById("memory");
  if (!box) return;
  let calls;
  try {
    ({ calls } = await api(`/v1/runs/${encodeURIComponent(id)}/memory`));
  } catch (err) {
    if (id === selected) box.replaceChildren(el("h2", {}, "Memory"), failed("the memory", err, () => loadMemory(id)));
    return;
  }
  if (id !== selected) return;
  box.replaceChildren(el("h2", {}, `Memory (${calls.length} calls)`),
    ...(calls.length ? [] : [el("p", { class: "muted" }, "No call was given memory.")]),
    ...calls.map((c) => el("div", { class: "hyp" },
      el("div", { class: "label" }, el("strong", {}, c.role || "?"),
        el("span", { class: "muted" }, c.at ? clock(c.at) : ""),
        el("span", { class: "muted" }, `lookup ${c.lookup}` +
          (c.focus ? ` for ${c.focus.service} / ${c.focus.fault_class}` : " from the alert"))),
      el("div", { class: "verdict" }, c.sections.map((s) =>
        `${s.name} ${s.tokens} tok${s.omitted ? ` (${s.omitted} left out)` : ""}`).join(" · ")),
      ...(c.memory.length ? c.memory.map((m) => el("div", { class: "verdict" },
        el("code", {}, m.episode_id),
        ` score ${Number(m.score).toFixed(3)} · ${m.root_cause_service || "no service"} / ${m.fault_class || "?"}`,
        ` · was ${m.status}, now ${episodeNow(m)}`))
        : [el("div", { class: "verdict" }, "no past incidents")]),
      c.playbooks.length ? el("div", { class: "verdict" },
        `playbooks: ${c.playbooks.map((p) => `${p.id} v${p.version}`).join(", ")}`) : null)));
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
