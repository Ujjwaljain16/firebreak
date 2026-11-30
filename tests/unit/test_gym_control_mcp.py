"""Only the eval runner can drive the gym through MCP, and the server matches its pins (D-076).

Starts the real gym-control server over stdio (the gym's venv, no Docker: nothing here calls
the gym).
"""

from pathlib import Path

from firebreak.evals.gym import MANIFEST, SERVER, gym_control
from firebreak.tools.mcp_client import load_manifest

REPO = Path(__file__).resolve().parents[2]
WORKER_MANIFEST = REPO / "config" / "tools.manifest.toml"


def test_the_workers_manifest_has_no_gym_control_entry() -> None:
    worker = load_manifest(WORKER_MANIFEST)
    assert SERVER not in worker
    assert all("ground_truth" not in tools for tools in worker.values())


def test_only_the_eval_runner_loads_the_eval_manifest() -> None:
    readers = [
        p.relative_to(REPO).as_posix()
        for p in (REPO / "src").rglob("*.py")
        if MANIFEST.name in p.read_text(encoding="utf-8")
    ]
    assert readers == ["src/firebreak/evals/gym.py"]


async def test_the_server_matches_its_pins() -> None:
    async with gym_control() as tools:
        assert tools.allowed == set(load_manifest(MANIFEST)[SERVER])
        assert tools.disabled == {}
