// Approvals (report §16.1 screen 3): the decision card, used in a run's page and in the inbox.
// What the system will do comes first; the planner's reason comes after, labelled as such.
import { post } from "./api.js";
import { el, fill, until } from "./dom.js";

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

// `approval`: {id, expires_at}; `action`: the action record; `key`: what the person was shown.
// `me.may_decide` decides whether there are buttons. `onDecided(notice)` runs after any answer;
// `notice` is set when the decision was not recorded, for the page to keep after it reloads.
export function approvalCard({ approval, action, key, me, onDecided, title = "Waiting for your decision", runLink = null }) {
  const message = el("span", { class: "muted message" });
  const why = el("input", { type: "text", placeholder: "comment (optional)", maxlength: "2000" });
  const buttons = [];
  const decide = async (approve) => {
    buttons.forEach((b) => { b.disabled = true; });
    try {
      const result = await post(`/v1/approvals/${encodeURIComponent(approval.id)}/decision`,
        { approve, action_key: key, reason: why.value.trim() });
      message.textContent = `${result.status} by ${result.by}`;
      onDecided(null);
    } catch (err) {
      if (err.status === 409) {
        onDecided(`Not recorded: the request for ${change(action)} was already decided or has expired.`);
        return;
      }
      message.textContent = String(err.message);
      message.classList.add("error");
      buttons.forEach((b) => { b.disabled = false; });
    }
  };
  if (me && me.may_decide) {
    buttons.push(el("button", { class: "primary", onclick: () => decide(true) }, "Approve"),
      el("button", { class: "danger", onclick: () => decide(false) }, "Reject"));
  }
  return el("section", { class: "approval", "data-approval": approval.id },
    el("h2", {}, title),
    el("div", { class: "change" }, change(action)),
    el("dl", { class: "kv" },
      el("dt", {}, "what"), el("dd", {}, plainly(action)),
      el("dt", {}, "target"), el("dd", {}, action.target_service),
      el("dt", {}, "blast radius"), el("dd", {}, action.blast_radius || ""),
      el("dt", {}, "recovery criteria"), el("dd", {}, "It counts as recovered only if this stays clear at every check after the fix: ", el("code", {}, `not (${action.recovery_query})`)),
      el("dt", {}, "if it fails"), el("dd", {}, ifItFails(action)),
      el("dt", {}, "expiry"), el("dd", {}, `This request ${until(approval.expires_at)}; if nobody decides, the run escalates and nothing changes.`),
      runLink ? [el("dt", {}, "run"), el("dd", {}, runLink)] : null),
    action.reason
      ? el("div", { class: "generated" },
          el("span", { class: "chip" }, "planner's reason, generated from the diagnosis"), " ", action.reason)
      : null,
    buttons.length
      ? el("div", { class: "actions-row" }, why, ...buttons, message)
      : el("p", { class: "muted" }, `Your token's role (${me ? me.role : "?"}) can't decide approvals.`, message));
}

export function drawInbox(box, approvals, me, onDecided, notice = null) {
  fill(box, el("h2", { class: "page-title" }, `Approvals waiting (${approvals.length})`),
    notice ? el("p", { class: "notice error" }, notice) : null,
    ...(approvals.length ? [] : [el("p", { class: "muted" }, "Nothing is waiting for a decision.")]),
    ...approvals.map((a) => approvalCard({
      approval: a, action: a.action, key: a.action_key, me, onDecided,
      title: `${a.alertname || "alert"} · ${a.service || "?"}`,
      runLink: el("a", { href: `#/runs/${encodeURIComponent(a.run_id)}` }, a.run_id),
    })));
}
