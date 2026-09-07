"""POST /query/agent — GraphRAG with real multi-turn memory (LangGraph +
Postgres checkpointer), sitting alongside the existing stateless /query.

Everything except memory is deliberately identical to
_query_graphrag_impl (src/api/routes/query.py): same retrieval pipeline
(via services.agent.tools.search_knowledge_graph, a thin unmodified-logic
wrapper), same citations/subgraph-schema building (_build_citations/
_to_subgraph_schema, imported and reused, not duplicated), same
faithfulness self-audit, same query_log write query.py's own route
wrappers already do. The only new behavior: the answer is generated with
awareness of this thread's prior turns, via services.agent.graph's
checkpointed StateGraph.

thread_id = collection_id (or a fixed sentinel for the unscoped/global
case) - deliberately reusing the exact value chatStore.ts already
partitions its own localStorage history by (see that file's threadKey()),
so the frontend needs zero changes to get a stable, consistent thread per
folder if it's ever wired up to call this endpoint instead of /query.
"""

import asyncio
import time

from fastapi import APIRouter, Depends
from langchain_core.messages import HumanMessage
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies import get_db
from src.api.routes.query import _build_citations, _to_subgraph_schema
from src.api.schemas.query import QueryRequest, QueryResponse, RetrievalStats
from src.models.query_log import QueryLog
from src.services.agent.graph import get_agent_graph
from src.services.agent.tools import search_knowledge_graph
from src.services.generation.faithfulness import check_faithfulness

router = APIRouter()

_GLOBAL_THREAD = "__all__"  # matches chatStore.ts's ALL_PAPERS_KEY exactly


@router.post("/query/agent", response_model=QueryResponse)
async def query_agent(body: QueryRequest, db: AsyncSession = Depends(get_db)) -> QueryResponse:
    start = time.monotonic()
    collection_id = str(body.collection_id) if body.collection_id else None
    thread_id = collection_id or _GLOBAL_THREAD

    result = await search_knowledge_graph(
        body.query, collection_id=collection_id, top_k=body.top_k, hops=body.hops
    )

    # .invoke() (sync), not .ainvoke(): the checkpointer is a sync
    # PostgresSaver (see checkpointer.py's docstring — psycopg's async mode
    # can't run under uvicorn's Windows event loop), so the whole graph run
    # goes through one asyncio.to_thread, same convention as the sync
    # OpenAI SDK calls elsewhere in this codebase.
    graph = await get_agent_graph()
    state = await asyncio.to_thread(
        graph.invoke,
        {"messages": [HumanMessage(content=body.query)], "context_text": result.context_text},
        config={"configurable": {"thread_id": thread_id}},
    )
    answer = state["messages"][-1].content

    citations = await _build_citations(db, result.ranked, result.seeds)
    warning = await asyncio.to_thread(check_faithfulness, answer, result.context_text)

    db.add(
        QueryLog(
            query_text=body.query,
            graphrag_answer=answer,
            retrieved_nodes=[s.node.node_id for s in result.ranked.nodes],
            latency_ms=int((time.monotonic() - start) * 1000),
        )
    )

    return QueryResponse(
        answer=answer,
        citations=citations,
        retrieved_subgraph=_to_subgraph_schema(result.ranked),
        retrieval_stats=RetrievalStats(
            entity_seeds=len(result.seeds.entities),
            chunk_seeds=len(result.seeds.chunks),
            graph_nodes=result.graph_nodes_count,
            ranked_nodes=len(result.ranked.nodes),
            context_tokens=result.context_tokens,
            context_truncated=result.context_truncated,
            latency_ms=int((time.monotonic() - start) * 1000),
            enumerative=result.enumerative,
            edges_available=result.edges_available,
        ),
        warning=warning,
    )
