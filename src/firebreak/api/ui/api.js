// The API, with the token kept for this browser session only.

let token = sessionStorage.getItem("firebreak.token");
let onSignedOut = () => {};

export function signedIn() { return Boolean(token); }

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
  const resp = await fetch(`/v1/runs/${encodeURIComponent(runId)}/events`, { headers, signal });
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
