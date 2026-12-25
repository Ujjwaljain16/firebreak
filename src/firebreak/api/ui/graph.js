// The graph view: the agent's LangGraph topology from `/graph`, nodes coloured by state, with
// how many times each node ran and each edge was taken. Laid out on a fixed grid per agent.
import { el, fill, svg } from "./dom.js";

const LAYOUT = {
  "single-agent": { __start__: [50, 70], single_agent: [220, 70], __end__: [390, 70] },
  "multi-agent": {
    __start__: [40, 110], lead: [170, 110], investigator: [340, 36], verifier: [340, 184],
    finalize: [510, 110], __end__: [640, 110],
  },
  // The single agent on its own row, over the team it may hand over to
  adaptive: {
    __start__: [40, 30], single_agent: [170, 30], lead: [170, 170], investigator: [340, 96],
    verifier: [340, 244], finalize: [510, 170], __end__: [640, 100],
  },
};
const W = 120, H = 40; // a node's box

function label(id) { return id === "__start__" ? "start" : id === "__end__" ? "end" : id.replace("_", " "); }

// A curve bowed to the left of its direction, so A→B and B→A don't draw over each other
function edgePath([x1, y1], [x2, y2]) {
  const dx = x2 - x1, dy = y2 - y1, len = Math.hypot(dx, dy) || 1;
  const ux = dx / len, uy = dy / len;
  const sx = x1 + ux * (W / 2 + 2) * Math.abs(ux) + ux * 4, sy = y1 + uy * (H / 2 + 2) * Math.abs(uy) + uy * 4;
  const ex = x2 - ux * (W / 2 + 6) * Math.abs(ux) - ux * 4, ey = y2 - uy * (H / 2 + 6) * Math.abs(uy) - uy * 4;
  const bow = 16, cx = (sx + ex) / 2 + uy * bow, cy = (sy + ey) / 2 - ux * bow;
  return { d: `M${sx},${sy} Q${cx},${cy} ${ex},${ey}`, mx: (sx + 2 * cx + ex) / 4, my: (sy + 2 * cy + ey) / 4 };
}

export function drawGraph(box, view) {
  const at = LAYOUT[view.agent];
  if (!at || !view.nodes.length) {
    fill(box, el("h2", {}, "Graph"), el("p", { class: "muted" }, `${view.agent} is a baseline: it has no graph.`));
    return;
  }
  const xs = Object.values(at).map(([x]) => x), ys = Object.values(at).map(([, y]) => y);
  const width = Math.max(...xs) + W / 2 + 20, height = Math.max(...ys) + H / 2 + 20;
  const state = Object.fromEntries(view.nodes.map((n) => [n.id, n]));
  const drawn = svg("svg", { viewBox: `0 0 ${width} ${height}`, width, class: "graph", role: "img", "aria-label": `${view.agent} graph` },
    svg("defs", {}, svg("marker", { id: "arrow", viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: "auto-start-reverse" },
      svg("path", { d: "M0,0 L10,5 L0,10 z", class: "arrowhead" }))),
    ...view.edges.map((e) => {
      const { d, mx, my } = edgePath(at[e.from], at[e.to]);
      return svg("g", { class: `edge${e.taken ? " taken" : ""}`, "data-from": e.from, "data-to": e.to, "data-taken": e.taken },
        svg("path", { d, "marker-end": "url(#arrow)" }),
        e.taken ? svg("text", { x: mx, y: my + 4, "text-anchor": "middle", class: "count" }, `×${e.taken}`) : null);
    }),
    ...Object.entries(at).map(([id, [x, y]]) => {
      const node = state[id];
      const terminal = id === "__start__" || id === "__end__";
      const s = terminal ? "terminal" : node.state;
      return svg("g", { class: `node n-${s}`, "data-node": id, "data-state": s, "data-runs": node ? node.runs : "" },
        svg("rect", { x: x - W / 2, y: y - H / 2, width: W, height: H, rx: terminal ? 20 : 6 }),
        svg("text", { x, y: y + (node && node.runs ? -1 : 4), "text-anchor": "middle", class: "name" }, label(id)),
        node && node.runs ? svg("text", { x, y: y + 13, "text-anchor": "middle", class: "runs" }, `${s} · ran ${node.runs}×`) : null);
    }));
  fill(box, el("h2", {}, "Graph"), drawn,
    el("p", { class: "muted legend" }, "pending · running · done · failed — counts on edges are how often each was taken"));
}
