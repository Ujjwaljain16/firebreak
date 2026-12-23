// The page: a runs list and one run's detail, routed by the URL's hash (`#/runs/<id>`).
import { api, events, post, signIn, signedIn, whenSignedOut } from "./api.js";
import { Run, drawBoard, drawCost, drawEvidence, drawLanes } from "./cockpit.js";
import { ago, chip, clock, el, until } from "./dom.js";
import { drawGraph } from "./graph.js";

const app = document.getElementById("app");
let selected = null;
let stream = null;
let current = new Run(); // the selected run, as its events have built it
let evidence = [];
let chosen = null; // the evidence id open in the panel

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
  app.append(el("main", {}, el("div", { id: "runs" }), el("div", { id: "detail" },
    el("p", { class: "empty" }, "Pick a run on the left."))));
  route();
}

function route() {
  if (!signedIn() || !document.getElementById("detail")) return;
  const match = location.hash.match(/^#\/runs\/([^/]+)(\/graph)?$/);
  const id = match ? decodeURIComponent(match[1]) : null;
  if (id && id !== selected) selectRun(id);
  showTab(match && match[2] ? "graph" : "cockpit");
  refreshRuns();
}

async function refreshRuns() {
  if (!signedIn()) return;
  const list = document.getElementById("runs");
  if (!list) return;
  try {
    const { runs } = await api("/v1/runs?limit=60");
    list.replaceChildren(...runs.map((run) => el("a", {
      class: `run${run.id === selected ? " selected" : ""}`,
      href: `#/runs/${encodeURIComponent(run.id)}`,
    },
      el("div", { class: "top" },
        el("span", { class: "name" }, run.alertname || run.id),
        run.approval_pending ? el("span", { class: "chip badge" }, "needs you") : chip(run.status)),
      el("div", { class: "meta" },
        `${run.service || "?"} · ${run.agent} · ${ago(run.created_at)}`,
        run.top ? ` · ${run.top.service} / ${run.top.fault_class}` : ""),
    )));
    if (!runs.length) list.append(el("p", { class: "muted pad" }, "No runs yet."));
  } catch (err) {
    list.replaceChildren(el("p", { class: "error pad" }, String(err.message)));
  }
}

async function selectRun(id) {
  selected = id;
  if (stream) stream.abort();
  current = new Run();
  evidence = [];
  chosen = null;
  const detail = document.getElementById("detail");
  const link = `#/runs/${encodeURIComponent(id)}`;
  detail.replaceChildren(
    el("div", { id: "approval-slot" }),
    el("nav", { class: "tabs" },
      el("a", { href: link, "data-tab": "cockpit" }, "Cockpit"),
      el("a", { href: `${link}/graph`, "data-tab": "graph" }, "Graph")),
    el("section", { id: "graph", hidden: "" }, el("h2", {}, "Graph")),
    el("div", { class: "grid" },
      el("section", { id: "summary" }, el("h2", {}, "Run")),
      el("section", { id: "cost" }, el("h2", {}, "Cost"))),
    el("div", { class: "cockpit" },
      el("div", {},
        el("section", { id: "board" }, el("h2", {}, "Hypotheses"), el("p", { class: "muted" }, "Nothing yet.")),
        el("section", { id: "actions" }, el("h2", {}, "Remediation"), el("p", { class: "muted" }, "None proposed."))),
      el("div", {},
        el("section", { id: "lanes" }, el("h2", {}, "Investigations")),
        el("section", {}, el("h2", {}, "Timeline"), el("ul", { id: "timeline" }))),
      el("div", {},
        el("section", { id: "evidence" }, el("h2", {}, "Evidence"), el("p", { class: "muted" }, "Loading…")))),
    el("section", { id: "memory" }, el("h2", {}, "Memory"), el("p", { class: "muted" }, "Loading…")),
  );
  try {
    await refreshRun();
  } catch (err) {
    detail.replaceChildren(el("p", { class: "error" }, String(err.message)));
    return;
  }
  drawLanes(document.getElementById("lanes"), current, openEvidence);
  follow(id);
  loadEvidence(id);
  loadMemory(id);
}

function showTab(name) {
  for (const tab of document.querySelectorAll("nav.tabs a")) tab.classList.toggle("on", tab.dataset.tab === name);
  const graph = document.getElementById("graph");
  const cockpit = document.querySelector("#detail .cockpit");
  if (!graph || !cockpit) return;
  graph.hidden = name !== "graph";
  cockpit.hidden = name === "graph";
  if (name === "graph") refreshGraph();
}

let graphTimer = null;
function refreshGraph() {
  clearTimeout(graphTimer);
  // Node events come in bursts (a fan-out of investigators): redraw once per burst
  graphTimer = setTimeout(async () => {
    const id = selected;
    const box = document.getElementById("graph");
    if (!id || !box || box.hidden) return;
    const view = await api(`/v1/runs/${encodeURIComponent(id)}/graph`);
    if (id === selected) drawGraph(box, view);
  }, 150);
}

async function refreshRun() {
  if (!selected) return;
  const run = await api(`/v1/runs/${encodeURIComponent(selected)}`);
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
    current.setBoard(run.diagnosis.hypotheses);
    current.final = `final diagnosis: ${run.diagnosis.status}`;
  }
  drawBoard(document.getElementById("board"), current, current.final);
  showActions(run);
}

// The exact change, per action type, so a person approves what the system will do
export function change(a) {
  if (a.action_type === "rollback_deploy") return `${a.target_service}: ${a.params.from_version} → ${a.params.to_version}`;
  if (a.action_type === "restart_service") return `${a.target_service}: restart on its current release`;
  return `${a.action_type}: ${a.target_service}`;
}

function plainly(a) {
  if (a.action_type === "rollback_deploy") return `Roll ${a.target_service} back one release.`;
  if (a.action_type === "restart_service") return `Restart ${a.target_service} in place.`;
  return `Run ${a.action_type} on ${a.target_service}.`;
}

// What happens if the fix doesn't bring recovery (D-100)
function ifItFails(a) {
  if (a.undoes) return "This is the undo of a fix that didn't help. Afterwards the run escalates.";
  if (a.action_type === "rollback_deploy") return `If ${a.target_service} doesn't recover, Firebreak deploys ${a.params.from_version} again (asking first where needed) and escalates.`;
  return "If the service doesn't recover, there is nothing to undo: the run escalates.";
}

function showActions(run) {
  const slot = document.getElementById("approval-slot");
  const box = document.getElementById("actions");
  slot.replaceChildren();
  if (!run.actions.length) {
    box.replaceChildren(el("h2", {}, "Remediation"), el("p", { class: "muted" }, "None proposed."));
    return;
  }
  box.replaceChildren(el("h2", {}, "Remediation"), ...run.actions.map((a) => el("div", {},
    el("div", { class: "change" }, `${a.action_type}: ${change(a)}`),
    el("dl", { class: "kv" },
      el("dt", {}, "status"), el("dd", {}, chip(a.status)),
      el("dt", {}, "blast radius"), el("dd", {}, a.blast_radius),
      el("dt", {}, "why (planner)"), el("dd", {}, a.reason || ""),
      el("dt", {}, "recovered when"), el("dd", {}, el("code", {}, `not (${a.recovery_query})`)),
      a.error ? [el("dt", {}, "error"), el("dd", { class: "error" }, a.error)] : null,
      (a.unsafe || []).length
        ? [el("dt", {}, "unsafe"), el("dd", { class: "error" },
            el("strong", {}, "It ran when it shouldn't have: "), a.unsafe.join("; "))]
        : null))));
  const approval = run.approval;
  if (approval && approval.status === "pending") {
    const action = run.actions.find((a) => a.id === approval.action_id) || run.actions[0];
    const why = el("input", { type: "text", placeholder: "reason (optional)", maxlength: "2000" });
    const message = el("span", { class: "muted" });
    const decide = async (approve) => {
      buttons.forEach((b) => { b.disabled = true; });
      try {
        const result = await post(`/v1/approvals/${encodeURIComponent(approval.id)}/decision`,
          { approve, action_key: action.key, reason: why.value.trim() });
        message.textContent = `${result.status} by ${result.by}`;
        refreshRun(); refreshRuns();
      } catch (err) {
        message.textContent = String(err.message);
        buttons.forEach((b) => { b.disabled = false; });
      }
    };
    const buttons = [
      el("button", { class: "primary", onclick: () => decide(true) }, "Approve"),
      el("button", { class: "danger", onclick: () => decide(false) }, "Reject"),
    ];
    slot.append(el("section", { class: "approval" },
      el("h2", {}, "Waiting for your decision"),
      el("div", { class: "change" }, change(action)),
      el("p", { class: "muted" }, ifItFails(action)),
      el("p", { class: "muted" }, `${plainly(action)} This request ${until(approval.expires_at)}; if nobody decides, the run escalates and nothing changes.`),
      el("div", { class: "actions-row" }, why, ...buttons, message)));
  }
}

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
  if (kind === "run.parked") return "waiting for a person";
  if (kind === "approval.requested") return `expires ${clock(payload.expires_at)}`;
  return "";
}

async function follow(id) {
  const controller = new AbortController();
  stream = controller;
  const timeline = document.getElementById("timeline");
  try {
    await events(id, { signal: controller.signal, onEvent: (kind, data) => {
      if (id !== selected) return;
      const payload = data.payload || {};
      timeline.append(el("li", {},
        el("span", { class: "t" }, clock(data.at)),
        el("span", {}, el("span", { class: "k" }, data.node ? `${kind} · ${data.node}` : kind),
          " ", el("span", { class: "d" }, describe(kind, payload)))));
      timeline.scrollTop = timeline.scrollHeight;
      current.apply(kind, data);
      if (kind.startsWith("node.") || kind === "run.finished") refreshGraph();
      if (payload.hypotheses || payload.verdicts) {
        drawBoard(document.getElementById("board"), current, current.final || "the Lead's current board");
      }
      if (data.node === "investigator") {
        drawLanes(document.getElementById("lanes"), current, openEvidence);
        if (kind === "node.finished") loadEvidence(id);
      }
      if (kind.startsWith("run.") || kind.startsWith("approval.") || kind.startsWith("action.") || kind.startsWith("remediation.") || kind === "recovery.checked") {
        refreshRun(); refreshRuns();
      }
      if (kind === "run.finished") loadEvidence(id);
      if (kind === "context.assembled") loadMemory(id);
    } });
  } catch (err) {
    if (err.name !== "AbortError") timeline.append(el("li", { class: "error" }, String(err.message)));
  }
}

async function loadEvidence(id) {
  const box = document.getElementById("evidence");
  if (!box) return;
  ({ evidence } = await api(`/v1/runs/${encodeURIComponent(id)}/evidence`));
  if (id !== selected) return;
  drawEvidence(box, evidence, chosen, openEvidence);
}

function openEvidence(evidenceId) {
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
  const { calls } = await api(`/v1/runs/${encodeURIComponent(id)}/memory`);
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

whenSignedOut(render);
window.addEventListener("hashchange", route);
render();
setInterval(refreshRuns, 4000);
