"""Traces of Firebreak's own work: an investigation, and the model and tool calls inside it.

They go to LangSmith when LANGSMITH_TRACING=true and LANGSMITH_API_KEY are set; otherwise every
span is a no-op. This is the only module that imports the trace backend, so replacing it with
an OTel-native store (P-008) stays a change to this file.
"""

from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import Any, Literal

import langsmith
from langsmith.run_trees import RunTree

type RunType = Literal["chain", "llm", "tool"]


class Span:
    def __init__(self, run: RunTree) -> None:
        self._run = run

    def finish(self, outputs: Mapping[str, Any]) -> None:
        # langsmith types `outputs` as a bare dict
        self._run.end(outputs=dict(outputs))  # pyright: ignore[reportUnknownMemberType]


@asynccontextmanager
async def span(
    name: str,
    run_type: RunType,
    inputs: Mapping[str, Any],
    *,
    metadata: Mapping[str, Any] | None = None,
) -> AsyncGenerator[Span]:
    """A traced step. Spans opened inside it become its children; an exception marks it failed."""
    async with langsmith.trace(
        name, run_type, inputs=dict(inputs), metadata=dict(metadata or {})
    ) as run:
        yield Span(run)
