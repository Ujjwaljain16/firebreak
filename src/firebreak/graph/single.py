# LangGraph ships without type stubs; strict checks stay on for everything else in this file
# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false

"""The M2 single agent as a one-node graph: the baseline the multi-agent graph is compared with.

Same loop, same prompt, same tools. Running it through LangGraph proves the graph runtime adds
nothing to the result, so any difference in the experiments comes from the topology.
"""

from typing import Any, NotRequired, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from firebreak.domain.diagnosis import Diagnosis
from firebreak.graph.investigator import investigate
from firebreak.graph.state import owned
from firebreak.harness.context import Briefing
from firebreak.harness.model_gateway import ModelGateway
from firebreak.harness.tool_gateway import ToolGateway


class SingleState(TypedDict):
    alert: dict[str, Any]
    diagnosis: NotRequired[Diagnosis]


def build(
    model: ModelGateway,
    tools: ToolGateway,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    *,
    briefing: Briefing | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    @owned("single_agent", {"diagnosis"})
    async def single_agent(state: SingleState) -> dict[str, Any]:
        return {"diagnosis": await investigate(state["alert"], model, tools, briefing=briefing)}

    graph = StateGraph(SingleState)
    graph.add_node("single_agent", single_agent)
    graph.add_edge(START, "single_agent")
    graph.add_edge("single_agent", END)
    return graph.compile(checkpointer=checkpointer or InMemorySaver())
