"""LangGraph StateGraph adding real multi-turn memory on top of the
existing (unmodified) GraphRAG generation prompt.

Design note (see the implementation plan's §1 and §3): retrieval runs as a
plain, deterministic pre-step (tools.search_knowledge_graph, called from
query_agent.py before this graph is invoked) rather than as a graph node
the LLM decides to call. Two reasons:
  1. Every /query call today always retrieves — there's no "skip retrieval"
     case to preserve, so a tool-selection round trip would only add
     latency (this session measured 90-100+ seconds per LLM call under
     free-tier quota pressure) with no behavior difference.
  2. RankedSubgraph/SeedResult hold custom node/edge classes that aren't
     naturally checkpoint-serializable - keeping them out of persisted
     graph State entirely (never even passed into .ainvoke()) sidesteps
     that risk completely, rather than depending on langgraph-checkpoint's
     pickle fallback for custom types.

So this graph's only persisted state is the message history (LangGraph's
own well-supported, natively serializable BaseMessage list) plus the
current turn's already-plain-string context text - both trivially safe to
checkpoint. The actual retrieved objects (ranked/seeds, for
citations/retrieved_subgraph) stay in query_agent.py's local scope and are
never threaded through the checkpointer.

generator.py's own _SYSTEM_PROMPT and llm_client.complete are reused
unmodified - this file only adds a <conversation_history> section to the
same flat system_prompt/user_prompt shape generator.py already uses
(XML-delimited, same security-hygiene reasoning as generator.py's own
2026-08-20 comment), since llm_client.complete's signature (deliberately
left untouched per the plan) only accepts two flat strings, not a
multi-turn messages list.

Live finding 2026-08-22 (see checkpointer.py's own docstring for the full
story): the checkpointer here is the sync PostgresSaver, not
AsyncPostgresSaver - psycopg's async mode can't run under uvicorn's
Windows event loop at all. A sync checkpointer only supports the graph's
sync .invoke(), not .ainvoke() - so this node is a plain sync function,
and query_agent.py runs the whole graph inside one asyncio.to_thread, the
same pattern this codebase already uses for the OpenAI sync SDK.
"""

from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages

from src.config import settings
from src.services.agent.checkpointer import get_checkpointer
from src.services.generation.generator import _SYSTEM_PROMPT
from src.utils import llm_client


class AgentState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]
    context_text: str  # this turn's fresh retrieval result, set before every invoke


def _format_history(messages: list[BaseMessage]) -> str:
    lines = [
        f"{'User' if isinstance(m, HumanMessage) else 'Assistant'}: {m.content}" for m in messages
    ]
    return "\n".join(lines)


def _generate(state: AgentState) -> dict:
    *history, latest = state["messages"]
    history_text = _format_history(history)
    sections = []
    if history_text:
        sections.append(f"<conversation_history>\n{history_text}\n</conversation_history>")
    sections.append(f"<context>\n{state['context_text']}\n</context>")
    sections.append(f"<question>\n{latest.content}\n</question>")

    answer = llm_client.complete(
        system_prompt=_SYSTEM_PROMPT,
        user_prompt="\n\n".join(sections),
        model=settings.generation_model,
        max_tokens=settings.generation_max_tokens,
        temperature=settings.generation_temperature,
    )
    return {"messages": [AIMessage(content=answer)]}


_builder = StateGraph(AgentState)
_builder.add_node("generate", _generate)
_builder.set_entry_point("generate")
_builder.add_edge("generate", END)

_compiled = None


async def get_agent_graph():
    """Compiled once, cached — same lazy-singleton shape as
    checkpointer.get_checkpointer(). Call from query_agent.py per request;
    subsequent calls just return the cached compiled graph."""
    global _compiled
    if _compiled is None:
        checkpointer = await get_checkpointer()
        _compiled = _builder.compile(checkpointer=checkpointer)
    return _compiled
