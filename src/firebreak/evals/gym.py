"""The gym, driven through its MCP server (decisions.md D-076).

The server runs in the gym's own environment and speaks stdio, so only this process can reach
it. Its tools are pinned in `config/eval.manifest.toml`, which the worker never reads: the
worker's manifest has no gym-control entry, and `ground_truth` stays out of an investigation.
"""

import asyncio
import os
import shutil
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters

from firebreak.tools.mcp_client import McpTools, load_manifest

REPO_ROOT = Path(__file__).resolve().parents[3]
MANIFEST = REPO_ROOT / "config" / "eval.manifest.toml"
SERVER = "gym-control"
# Besides reading, the eval runner may change the gym: run scenarios, deploy, reset
SIDE_EFFECTS = frozenset({"read", "gym"})


def server_params() -> StdioServerParameters:
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv not found on PATH")
    # The gym has its own venv; an inherited VIRTUAL_ENV only makes uv warn
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    return StdioServerParameters(
        command=uv,
        args=[
            *("run", "--directory", str(REPO_ROOT / "gym"), "--frozen", "--all-packages"),
            *("python", "-m", "gym_control.mcp_server"),
        ],
        env=env,
        cwd=REPO_ROOT,
    )


@asynccontextmanager
async def gym_control() -> AsyncGenerator[McpTools]:
    async with Client(server_params()) as client:
        tools = await McpTools.join(SERVER, client, load_manifest(MANIFEST), SIDE_EFFECTS)
        # Evals depend on every pinned tool: a changed server stops them before a run starts
        if tools.missing or set(tools.disabled):
            problems = sorted(tools.missing) + sorted(tools.disabled.values())
            raise RuntimeError(f"the gym-control server doesn't match its manifest: {problems}")
        yield tools


def call(name: str, arguments: dict[str, Any]) -> Any:
    """One gym call, through a server started for it (a second or two, against minutes)."""

    async def go() -> Any:
        async with gym_control() as tools:
            return await tools.call(name, arguments)

    return asyncio.run(go())
