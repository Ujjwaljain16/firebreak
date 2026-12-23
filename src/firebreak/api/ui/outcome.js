// What happened after a fix, kept apart: the change landing (execution) is not the service
// recovering. Everything here is read from the action's record and the run's events.
import { el } from "./dom.js";

// `log`: the run's events, in order, as {kind, data}
export function recoveryState(action, log) {
  const mine = (kind) => log.filter((e) => e.kind === kind && (e.data.payload || {}).action === action.id);
  const checked = log.filter((e) => e.kind === "recovery.checked" && e.data.task === action.id);
  if (checked.length) {
    const recovered = checked[checked.length - 1].data.payload.recovered;
    return recovered
      ? ["verified", "verified: the alert query stayed clear at every check"]
      : ["failed", "not recovered: the alert query was still firing at a check"];
  }
  const samples = mine("recovery.sampled");
  if (samples.length) {
    const last = samples[samples.length - 1].data.payload;
    return ["pending", `pending: ${samples.length} check${samples.length === 1 ? "" : "s"} so far, the alert ${last.firing ? "was still firing" : "was clear"} at the last`];
  }
  if (action.status === "succeeded") return ["pending", "not checked yet"];
  return ["none", `not applicable: the action's status is ${action.status}`];
}

export function recoveryRows(action, log) {
  const [state, text] = recoveryState(action, log);
  return [el("dt", {}, "execution"), el("dd", { "data-execution": action.status },
      action.status === "succeeded" ? "applied: the change landed (this is not recovery)" : action.status),
    el("dt", {}, "recovery"), el("dd", { class: `rec-${state}`, "data-recovery": state }, text)];
}

function span(seconds) {
  if (seconds === null || Number.isNaN(seconds)) return null;
  const s = Math.max(0, Math.round(seconds));
  return s < 90 ? `${s} s` : `${Math.floor(s / 60)} min ${s % 60} s`;
}

// The end-to-end summary of a finished run: how long each stage took, and the alert at the first
// and last recovery checks (both after the fix: nothing samples it before). Every figure is a
// difference of two recorded event times.
export function resolution(log) {
  const at = (e) => new Date(e.data.at).getTime();
  const first = (kind) => log.find((e) => e.kind === kind);
  const last = (kind) => [...log].reverse().find((e) => e.kind === kind);
  const gap = (a, b) => (a && b ? (at(b) - at(a)) / 1000 : null);
  const started = log[0];
  const finished = last("run.finished");
  const proposed = first("remediation.proposed");
  const rows = [
    ["end to end", span(gap(started, finished))],
    ["to a diagnosis and proposal", span(gap(started, proposed || finished))],
    ["waiting for a person", span(gap(first("approval.requested"), last("approval.decided")))],
    ["recovery checks", span(gap(first("recovery.sampled"), last("recovery.checked")))],
  ].filter(([, v]) => v !== null);
  const samples = log.filter((e) => e.kind === "recovery.sampled").map((e) => e.data.payload);
  const decided = last("approval.decided");
  return { rows,
    before: samples.length ? (samples[0].firing ? "firing" : "clear") : null,
    after: samples.length ? (samples[samples.length - 1].firing ? "firing" : "clear") : null,
    decidedBy: decided ? `${decided.data.payload.decision} by ${decided.data.payload.by}` : null };
}
