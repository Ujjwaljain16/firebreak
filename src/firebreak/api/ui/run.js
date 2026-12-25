// One run's detail: its panels, its live event stream, and replaying it once it has ended.
import { api, events, session } from "./api.js";
import { approvalCard, change } from "./approvals.js";
import { banners } from "./banners.js";
import { Run, drawBoard, drawCost, drawEvidence, drawLanes } from "./cockpit.js";
import { chip, clock, el, fill, skeleton } from "./dom.js";
import { drawGraph } from "./graph.js";
import { recoveryRows } from "./outcome.js";
import { drawReport } from "./report.js";
import { markOpened, refreshRuns } from "./runs.js";

let selected = null;
let stream = null;
let current = new Run(); // the selected run, as its events have built it
let evidenceError = null; // set when the evidence request failed
let evidence = null; // the run's evidence store, or null until it has loaded
let chosen = null; // the evidence id open in the panel
let lastRun = null; // the selected run, as GET /v1/runs/{id} last gave it
let pendingReplay = null; // a replay speed asked for in the URL, started once the log is in

// Opens a run, unless it is the one already open
export function openRun(id, replaySpeed) {
  if (id === selected) return;
  pendingReplay = replaySpeed;
  selectRun(id);
}

// Another page takes over: nothing of the run may draw on it
export function leaveRun() {
  selected = null;
  markOpened(null);
  if (stream) stream.abort();
  if (replaying) clearTimeout(replaying.timer);
  replaying = null;
}

async function selectRun(id) {
  selected = id;
  markOpened(id);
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

export function showTab(name) {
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
    slot.append(approvalCard({ approval, action, key: action.key, me: session.me,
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
