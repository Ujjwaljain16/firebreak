// The API, with the token kept for this browser session only.

// The published demo is a static copy: no server, so each request reads a recorded response
// from data/, under the name the site builder gave it (firebreak.api.static_site.data_name)
const RECORDED = document.documentElement.dataset.recorded === "1";

export function recorded() { return RECORDED; }

export function dataName(path) {
  const [where, query] = path.replace(/^\//, "").split("?");
  return `data/${where}${query ? `__${query.replace(/[^A-Za-z0-9]/g, "_")}` : ""}`;
}

let token = sessionStorage.getItem("firebreak.token");
let onSignedOut = () => {};
export const session = { me: null }; // who the token belongs to: /v1/me

export function signedIn() { return RECORDED || Boolean(token); }

export function signIn(value) {
  token = value;
  sessionStorage.setItem("firebreak.token", value);
}

export function signOut() {
  sessionStorage.removeItem("firebreak.token");
  token = null;
  onSignedOut();
}

export function whenSignedOut(callback) { onSignedOut = callback; }

export async function api(path, options = {}) {
  if (RECORDED) {
    if (options.method && options.method !== "GET") throw new Error("this is a recorded demo: nothing can be changed");
    const resp = await fetch(`${dataName(path)}.json`);
    if (!resp.ok) { const error = new Error(`${resp.status}: not in the recording`); error.status = 404; throw error; }
    return resp.json();
  }
  const resp = await fetch(path, {
    ...options,
    headers: { ...(options.headers || {}), Authorization: `Bearer ${token}` },
  });
  if (resp.status === 401) { signOut(); throw new Error("the token was refused"); }
  if (!resp.ok) {
    const error = new Error(`${resp.status}: ${(await resp.text()).slice(0, 300)}`);
    error.status = resp.status;
    throw error;
  }
  return resp.json();
}

export function post(path, body) {
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

// A run's event stream. EventSource can't send the token, so this reads the SSE frames itself.
// `onEvent(kind, data, seq)` is called per event; it resolves when the stream ends.
export async function events(runId, { after = 0, signal, onEvent }) {
  const headers = { Authorization: `Bearer ${token}` };
  if (after) headers["Last-Event-ID"] = String(after);
  const url = RECORDED ? `${dataName(`/v1/runs/${runId}/events`)}.sse` : `/v1/runs/${encodeURIComponent(runId)}/events`;
  const resp = await fetch(url, RECORDED ? { signal } : { headers, signal });
  if (!resp.ok) throw new Error(`${resp.status}: the event stream was refused`);
  const reader = resp.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += value;
    let cut;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const frame = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      const fields = {};
      for (const line of frame.split("\n")) {
        const at = line.indexOf(": ");
        if (at > 0) fields[line.slice(0, at)] = line.slice(at + 2);
      }
      if (fields.event) onEvent(fields.event, JSON.parse(fields.data || "{}"), Number(fields.id));
    }
  }
}
