"""Traces of Firebreak's own work: an investigation, and the model and tool calls inside it.

Each span goes to two places, both off unless configured:
- LangSmith, with prompts and outputs, when LANGSMITH_TRACING=true and LANGSMITH_API_KEY are set
  (the agent-trace store, D-106);
- OpenTelemetry over OTLP/HTTP, when FIREBREAK_OTEL_ENDPOINT is set, under the GenAI span names
  (`invoke_agent`, `chat`, `execute_tool`). This copy carries names, ids and token counts only,
  never a prompt or what a tool returned, so it can go to an ordinary trace backend.

This is the only module that imports either backend.
"""

import os
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import Any, Literal

import langsmith
from langsmith.run_trees import RunTree
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Status, StatusCode

type RunType = Literal["chain", "llm", "tool"]

_OPERATION: dict[RunType, str] = {"chain": "invoke_agent", "llm": "chat", "tool": "execute_tool"}
# Metadata worth copying onto the OTel span: identifiers, never content
_COPIED = ("run", "git", "prompt_version", "tier", "suite", "scenario")


_providers: list[TracerProvider] = []


def tracer_for(exporter: SpanExporter, *, batch: bool = False) -> trace.Tracer:
    """Firebreak's own provider, not the global one, so nothing else's spans mix in."""
    provider = TracerProvider(resource=Resource.create({"service.name": "firebreak"}))
    processor = BatchSpanProcessor(exporter) if batch else SimpleSpanProcessor(exporter)
    provider.add_span_processor(processor)
    _providers.append(provider)
    return provider.get_tracer("firebreak")


def flush() -> None:
    """Send what's batched now. A provider also flushes when the process exits."""
    for provider in _providers:
        provider.force_flush()


def otel_from_env() -> trace.Tracer:
    endpoint = os.environ.get("FIREBREAK_OTEL_ENDPOINT")
    if not endpoint:
        return trace.NoOpTracer()
    exporter = OTLPSpanExporter(endpoint=endpoint.rstrip("/") + "/v1/traces")
    return tracer_for(exporter, batch=True)


_tracer: trace.Tracer = otel_from_env()


def _otel_name(name: str, run_type: RunType, metadata: Mapping[str, Any]) -> str:
    if run_type == "chain":
        return f"invoke_agent {metadata.get('agent', name)}"
    if run_type == "llm":
        return f"chat {metadata.get('ls_model_name', name)}"
    return f"execute_tool {name}"


def _otel_attributes(name: str, run_type: RunType, metadata: Mapping[str, Any]) -> dict[str, Any]:
    attrs: dict[str, Any] = {"gen_ai.operation.name": _OPERATION[run_type]}
    if run_type == "chain":
        attrs["gen_ai.agent.name"] = str(metadata.get("agent", name))
    elif run_type == "llm":
        attrs["gen_ai.provider.name"] = str(metadata.get("ls_provider", "anthropic"))
        attrs["gen_ai.request.model"] = str(metadata.get("ls_model_name", ""))
        attrs["firebreak.role"] = name.removeprefix("model:")
    else:
        attrs["gen_ai.tool.name"] = name
    for key in _COPIED:
        if key in metadata:
            attrs[f"firebreak.{key}"] = str(metadata[key])
    return attrs


class Span:
    def __init__(self, run: RunTree, otel: trace.Span) -> None:
        self._run = run
        self._otel = otel

    def finish(self, outputs: Mapping[str, Any]) -> None:
        # langsmith types `outputs` as a bare dict
        self._run.end(outputs=dict(outputs))  # pyright: ignore[reportUnknownMemberType]
        usage = outputs.get("usage_metadata")
        if isinstance(usage, Mapping):
            for key in ("input_tokens", "output_tokens"):
                value = usage.get(key)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                if isinstance(value, int):
                    self._otel.set_attribute(f"gen_ai.usage.{key}", value)
        if isinstance(outputs.get("evidence_id"), str):
            self._otel.set_attribute("firebreak.evidence_id", outputs["evidence_id"])
        error = outputs.get("error")
        if error:
            self._otel.set_status(Status(StatusCode.ERROR, str(error)))


@asynccontextmanager
async def span(
    name: str,
    run_type: RunType,
    inputs: Mapping[str, Any],
    *,
    metadata: Mapping[str, Any] | None = None,
) -> AsyncGenerator[Span]:
    """A traced step. Spans opened inside it become its children; an exception marks it failed."""
    meta = dict(metadata or {})
    with _tracer.start_as_current_span(
        _otel_name(name, run_type, meta), attributes=_otel_attributes(name, run_type, meta)
    ) as otel:
        async with langsmith.trace(name, run_type, inputs=dict(inputs), metadata=meta) as run:
            yield Span(run, otel)
