"""A run's graph for the cockpit's graph view: the agent's topology, and from the run's events
how far each node got and how often each edge was taken (report §15.2 `/graph`).

The topology is written out here rather than read from the compiled graph, which needs a model
and tools to build. A test holds it equal to what LangGraph compiles.
"""

from collections import Counter
from collections.abc import Sequence
from typing import Any

from firebreak.harness.run_events import Event

START, END = "__start__", "__end__"

TOPOLOGY: dict[str, tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = {
    "single-agent": (
        ("single_agent",),
        ((START, "single_agent"), ("single_agent", END)),
    ),
    "multi-agent": (
        ("lead", "investigator", "verifier", "finalize"),
        (
            (START, "lead"),
            ("lead", "investigator"),
            ("lead", "verifier"),
            ("lead", "finalize"),
            ("investigator", "lead"),
            ("verifier", "lead"),
            ("verifier", "finalize"),
            ("finalize", END),
        ),
    ),
}
# The single agent, then either its answer or the team, which starts at its Lead
_team_nodes, _team_edges = TOPOLOGY["multi-agent"]
TOPOLOGY["adaptive"] = (
    ("single_agent", *_team_nodes),
    (
        *TOPOLOGY["single-agent"][1],
        ("single_agent", "lead"),
        *(e for e in _team_edges if e != (START, "lead")),
    ),
)

ENDED = {"completed", "escalated", "failed", "cancelled"}


def view(agent: str, run_status: str, events: Sequence[Event]) -> dict[str, Any]:
    """Nodes with their state (`pending`, `running`, `done`, `failed`) and run count, and edges
    with how many times they were taken. Baselines have no graph: both lists are empty."""
    names, edges = TOPOLOGY.get(agent, ((), ()))
    started: dict[str, str] = {}  # task id -> node, in the order they started
    finished: dict[str, bool] = {}  # task id -> whether it failed
    for e in events:
        if e.node not in names or e.task is None:
            continue
        if e.kind == "node.started":
            started.setdefault(e.task, e.node)
        elif e.kind == "node.finished":
            started.setdefault(e.task, e.node)
            finished[e.task] = "error" in e.payload

    # Tasks started together are one step; parallel investigators start back to back. Each task
    # arrived over the edge from the step before it, and a fan-in arrives once.
    steps: list[tuple[str, int]] = []
    for node in started.values():
        if steps and steps[-1][0] == node:
            steps[-1] = (node, steps[-1][1] + 1)
        else:
            steps.append((node, 1))
    taken: Counter[tuple[str, str]] = Counter()
    previous = START
    for node, count in steps:
        taken[(previous, node)] += count
        previous = node
    clean = all(t in finished and not finished[t] for t in started)
    if steps and run_status in ENDED and clean and (previous, END) in edges:
        taken[(previous, END)] += 1

    ended = run_status in ENDED
    nodes: list[dict[str, Any]] = []
    for name in names:
        tasks = [t for t, n in started.items() if n == name]
        if not tasks:
            state = "pending"
        elif any(finished.get(t) for t in tasks):
            state = "failed"
        elif all(t in finished for t in tasks):
            state = "done"
        else:
            # Started and never finished: still going, unless the run is over
            state = "failed" if ended else "running"
        nodes.append({"id": name, "state": state, "runs": len(tasks)})
    return {
        "agent": agent,
        "nodes": nodes,
        "edges": [{"from": a, "to": b, "taken": taken[(a, b)]} for a, b in edges],
    }
