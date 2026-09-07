"""POST /query/vanilla — the vanilla RAG baseline endpoint (INGEST-005).
POST /query — the GraphRAG endpoint (RETRIEVAL-005), built on top of the
retrieve_seeds -> retrieve_subgraph -> score_subgraph -> build_context chain
RETRIEVAL-001 through -004 already built.
POST /query/compare — built RETRIEVAL-006, runs both of the above for the
same query and returns them side by side.
POST /query/compare/{query_log_id}/vote — COMPARE-002, records which of the
two compared answers the user thought was better.

Both query_graphrag and query_vanilla call their LLM generator through
`asyncio.to_thread` rather than directly — llm_client.complete() is a
blocking sync call (the OpenAI SDK's sync client), and calling it straight
from an `async def` blocks the whole event loop for the call's full
duration. That was invisible with one request in flight at a time, but
/query/compare runs both pipelines concurrently via asyncio.gather(), and
without to_thread the two LLM calls (each the dominant cost, seconds vs
tens of ms for the rest of the pipeline) would just serialize back-to-back
on the same thread — silently failing the ticket's own "latency =
max(graphrag_time, vanilla_time), not the sum" acceptance criterion. Only
the LLM call is wrapped, not the faster embed()/query_similar() calls —
those are fast enough that the extra thread-hop isn't worth it.
"""

import asyncio
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies import get_db
from src.api.rate_limit import limiter
from src.api.schemas.query import (
    Citation,
    CompareHistoryItem,
    CompareQueryRequest,
    CompareQueryResponse,
    CompareVoteRequest,
    QueryRequest,
    QueryResponse,
    RetrievalStats,
    RetrievedSubgraphSchema,
    SourceChunk,
    SubgraphEdgeSchema,
    SubgraphNodeSchema,
    VanillaQueryRequest,
    VanillaQueryResponse,
)
from src.db import AsyncSessionLocal
from src.models.paper import Paper
from src.models.query_log import QueryLog
from src.repositories import query_log_repository
from src.services.generation.faithfulness import check_faithfulness
from src.services.generation.generator import generate_answer as generate_graphrag_answer
from src.services.retrieval.context_builder import build_context
from src.services.retrieval.graph_retriever import retrieve_subgraph_for_query
from src.services.retrieval.hybrid_scorer import RankedSubgraph, score_subgraph
from src.services.retrieval.vector_retriever import SeedResult, retrieve_seeds
from src.services.vanilla_rag.generator import generate_answer
from src.services.vanilla_rag.retriever import retrieve

router = APIRouter()


@router.post("/query/compare", response_model=CompareQueryResponse)
@limiter.limit("30/minute")  # §5.1: two LLM calls per request
async def query_compare(
    request: Request, body: CompareQueryRequest, db: AsyncSession = Depends(get_db)
) -> CompareQueryResponse:
    """Each pipeline gets its own AsyncSession — SQLAlchemy's AsyncSession
    isn't safe for concurrent use from two tasks at once, and
    _query_graphrag_impl/query_vanilla are called directly as plain async
    functions here (not through FastAPI's routing), so a single
    Depends(get_db) session isn't available or appropriate anyway. The `db`
    session here is only used afterward, to persist the query_log row
    COMPARE-002's vote endpoint attaches to."""
    start = time.monotonic()
    async with AsyncSessionLocal() as graphrag_db, AsyncSessionLocal() as vanilla_db:
        graphrag_result, vanilla_result = await asyncio.gather(
            _query_graphrag_impl(
                QueryRequest(
                    query=body.query,
                    top_k=body.top_k,
                    hops=body.hops,
                    collection_id=body.collection_id,
                ),
                graphrag_db,
            ),
            # _query_vanilla_impl, not query_vanilla directly (2026-08-22
            # live finding, same pattern as _query_graphrag_impl below):
            # query_vanilla the route function now also writes its own
            # single-pipeline QueryLog row - calling it here would give
            # every compare query two rows (one combined, one vanilla-only
            # duplicate) instead of the one combined row this function
            # already writes further down.
            _query_vanilla_impl(
                VanillaQueryRequest(
                    query=body.query,
                    top_k=body.vanilla_top_k,
                    collection_id=body.collection_id,
                ),
                vanilla_db,
            ),
        )
    total_latency_ms = int((time.monotonic() - start) * 1000)

    # Not query_log_repository.create() — its session.refresh() is a second
    # DB round-trip only needed for server-generated columns. `id` here is a
    # client-side uuid4 default, already set on the instance after flush(),
    # so skipping refresh halves the latency this persistence step adds to
    # the response (mattered enough to trip this file's own parallelism
    # timing test — see test_compare_runs_both_pipelines_in_parallel).
    log = QueryLog(
        query_text=body.query,
        graphrag_answer=graphrag_result.answer,
        vanilla_answer=vanilla_result.answer,
        # Full payloads (citations/subgraph/sources/stats), not just the
        # answer text - lets /query/compare/history reopen a past
        # comparison faithfully instead of showing bare text.
        graphrag_response=graphrag_result.model_dump(mode="json"),
        vanilla_response=vanilla_result.model_dump(mode="json"),
        latency_ms=total_latency_ms,
    )
    db.add(log)
    await db.flush()

    return CompareQueryResponse(
        graphrag=graphrag_result,
        vanilla=vanilla_result,
        total_latency_ms=total_latency_ms,
        query_log_id=str(log.id),
    )


@router.post("/query/compare/{query_log_id}/vote", status_code=204)
async def vote_compare(
    query_log_id: uuid.UUID, request: CompareVoteRequest, db: AsyncSession = Depends(get_db)
) -> None:
    """COMPARE-002. A plain UPDATE, not append-only — re-voting on the same
    query_log_id just overwrites the previous verdict, which is what "user
    can change vote within session" means: the frontend re-POSTs on click,
    there's no separate session/vote-id to track."""
    log = await query_log_repository.get_by_id(db, query_log_id)
    if log is None:
        raise HTTPException(status_code=404, detail="query_log not found")
    log.compare_verdict = request.verdict


@router.get("/query/compare/history", response_model=list[CompareHistoryItem])
async def query_compare_history(db: AsyncSession = Depends(get_db)) -> list[CompareHistoryItem]:
    """Real compare rows only - filtered on both answer columns being set,
    same distinction _build_citations' own docstring era established:
    plain /query and /query/vanilla now write their own query_log rows too
    (this session's earlier fix), and those only ever populate one of the
    two answer columns, never both."""
    result = await db.execute(
        select(QueryLog)
        .where(QueryLog.graphrag_answer.is_not(None), QueryLog.vanilla_answer.is_not(None))
        .order_by(QueryLog.created_at.desc())
        .limit(50)
    )
    items = []
    for log in result.scalars().all():
        items.append(
            CompareHistoryItem(
                query_log_id=str(log.id),
                query_text=log.query_text,
                created_at=log.created_at,
                compare_verdict=log.compare_verdict,
                total_latency_ms=log.latency_ms or 0,
                graphrag=QueryResponse(**log.graphrag_response) if log.graphrag_response else None,
                vanilla=VanillaQueryResponse(**log.vanilla_response)
                if log.vanilla_response
                else None,
            )
        )
    return items


@router.delete("/query/compare/history/{query_log_id}", status_code=204)
async def delete_compare_history(
    query_log_id: uuid.UUID, db: AsyncSession = Depends(get_db)
) -> None:
    log = await query_log_repository.get_by_id(db, query_log_id)
    if log is None:
        raise HTTPException(status_code=404, detail="query_log not found")
    await db.delete(log)


@router.post("/query", response_model=QueryResponse)
@limiter.limit("60/minute")  # §5.1: each query = LLM API call
async def query_graphrag(
    request: Request, body: QueryRequest, db: AsyncSession = Depends(get_db)
) -> QueryResponse:
    result = await _query_graphrag_impl(body, db)
    # Live finding 2026-08-22: only /query/compare ever wrote a query_log
    # row (its own combined graphrag+vanilla one) - every real Chat-page
    # question through this plain /query endpoint left zero record in
    # Postgres. get_db's own commit-on-success covers this add, no
    # explicit flush/commit needed (nothing here reads log.id back).
    db.add(
        QueryLog(
            query_text=body.query,
            graphrag_answer=result.answer,
            retrieved_nodes=[n.id for n in result.retrieved_subgraph.nodes],
            latency_ms=result.retrieval_stats.latency_ms,
        )
    )
    return result


async def _query_graphrag_impl(body: QueryRequest, db: AsyncSession) -> QueryResponse:
    """The actual /query implementation, split out from the rate-limited
    route above so query_compare can call it directly without re-triggering
    /query's own decorator (and without needing a Starlette Request to pass
    it — query_compare only has body models to hand it)."""
    start = time.monotonic()

    collection_id = str(body.collection_id) if body.collection_id else None
    seeds = retrieve_seeds(body.query, collection_id=collection_id)
    plan = await retrieve_subgraph_for_query(
        body.query, seeds, hops=body.hops, collection_id=collection_id
    )
    subgraph = plan.subgraph
    # plan.seeds, not the original `seeds` — for the enumerative path this
    # has its chunks narrowed to the resolved anchor's own paper(s), so
    # RELEVANT TEXT CHUNKS doesn't pull in noise from whatever the original
    # unscoped global chunk search happened to match (see
    # graph_retriever._scope_chunks_to_anchor). Identical to `seeds` for
    # every non-enumerative query.
    seeds = plan.seeds
    # Enumerative path is already the complete (safety-capped-only) edge
    # set — no similarity-based top-k cut on top of it, that's the whole
    # point (see graph_retriever.py's retrieve_exhaustive docstring).
    # score_subgraph still runs, purely to order/dedupe for display.
    top_k = len(subgraph.nodes) if plan.enumerative else body.top_k
    ranked = score_subgraph(subgraph, seeds, query=body.query, top_k=top_k)
    context = build_context(ranked, seeds)
    answer = await asyncio.to_thread(generate_graphrag_answer, body.query, context)
    citations = await _build_citations(db, ranked, seeds)
    # POLISH-006: a second LLM call, after the primary answer — checked
    # against the same context it was generated from. Sequential (needs the
    # finished answer), not parallelized with anything else in this path.
    warning = await asyncio.to_thread(check_faithfulness, answer, context.text)

    return QueryResponse(
        answer=answer,
        citations=citations,
        retrieved_subgraph=_to_subgraph_schema(ranked),
        retrieval_stats=RetrievalStats(
            entity_seeds=len(seeds.entities),
            chunk_seeds=len(seeds.chunks),
            graph_nodes=len(subgraph.nodes),
            ranked_nodes=len(ranked.nodes),
            context_tokens=context.token_count,
            context_truncated=context.truncated,
            latency_ms=int((time.monotonic() - start) * 1000),
            enumerative=plan.enumerative,
            edges_available=plan.edges_available,
        ),
        warning=warning,
    )


def _to_subgraph_schema(ranked: RankedSubgraph) -> RetrievedSubgraphSchema:
    return RetrievedSubgraphSchema(
        nodes=[
            SubgraphNodeSchema(
                id=s.node.node_id,
                labels=s.node.labels,
                properties=s.node.properties,
                score=s.score,
                vector_similarity=s.vector_similarity,
                graph_distance=s.graph_distance,
                avg_edge_confidence=s.avg_edge_confidence,
            )
            for s in ranked.nodes
        ],
        edges=[
            SubgraphEdgeSchema(
                source=e.source_id, target=e.target_id, rel_type=e.rel_type, properties=e.properties
            )
            for e in ranked.edges
        ],
    )


async def _build_citations(
    db: AsyncSession, ranked: RankedSubgraph, seeds: SeedResult
) -> list[Citation]:
    """Citations come from the graph data itself — every Paper node that made
    the ranked subgraph, plus (title resolved via Postgres) any paper that
    only surfaced through a chunk match and never made the ranked top-K —
    not parsed out of the LLM's free-form answer, which would be fragile and
    can't guarantee "citations match actual papers in the collection".

    Live finding 2026-08-20: the "chunk match" fallback used to pull from
    seeds.paper_ids — the union of chunk-seed papers AND entity-seed papers
    (a shared entity's source_papers metadata, deliberately collection-
    agnostic — see vector_retriever.py). A paper could land in citations
    purely for being one entity's candidate source, never having
    contributed a single chunk of actual context the LLM saw, let alone
    being discussed in its answer — confirmed live (ELECTRA-vs-RoBERTa
    query): ALBERT and an out-of-collection paper both showed up in
    citations despite the answer only ever discussing ELECTRA/RoBERTa.
    Narrowed to seeds.chunks' own paper_ids specifically — every one of
    those chunks' raw text is guaranteed to have been offered to the LLM
    as literal context (context_builder.py's RELEVANT TEXT CHUNKS
    section), which entity-seed candidacy alone never guarantees."""
    citations: dict[str, Citation] = {}
    for scored in ranked.nodes:
        if "Paper" in scored.node.labels:
            paper_id = scored.node.properties.get("paper_id")
            if paper_id:
                citations[paper_id] = Citation(
                    paper_id=paper_id,
                    title=scored.node.properties.get("title"),
                    year=scored.node.properties.get("year"),
                )

    chunk_paper_ids = {c.paper_id for c in seeds.chunks if c.paper_id}
    missing = [pid for pid in chunk_paper_ids if pid not in citations]
    if missing:
        titles = await _paper_titles(db, set(missing))
        for paper_id in missing:
            citations[paper_id] = Citation(paper_id=paper_id, title=titles.get(paper_id), year=None)

    return list(citations.values())


@router.post("/query/vanilla", response_model=VanillaQueryResponse)
async def query_vanilla(
    request: VanillaQueryRequest, db: AsyncSession = Depends(get_db)
) -> VanillaQueryResponse:
    result = await _query_vanilla_impl(request, db)
    # Same live finding as query_graphrag's own log write above - a
    # standalone vanilla query previously left zero Postgres record.
    db.add(
        QueryLog(
            query_text=request.query,
            vanilla_answer=result.answer,
            latency_ms=result.latency_ms,
        )
    )
    return result


async def _paper_ids_for_collection(db: AsyncSession, collection_id: str) -> list[str]:
    """P0.1, 2026-08-25 — retrieve()'s per-paper quota needs the actual ids
    (one Qdrant query per paper), not just a count. vanilla_rag/retriever.py
    is deliberately DB-free (matches vector_retriever.py/store.py), so the
    route layer resolves this here and passes the plain list down."""
    result = await db.execute(select(Paper.id).where(Paper.collection_id == collection_id))
    return [str(pid) for pid in result.scalars().all()]


async def _query_vanilla_impl(
    request: VanillaQueryRequest, db: AsyncSession
) -> VanillaQueryResponse:
    """Split out from the route above, same reasoning as
    _query_graphrag_impl: query_compare calls this directly so its own
    combined-row log write isn't duplicated by this function's route
    wrapper also writing a vanilla-only row."""
    start = time.monotonic()

    collection_id = str(request.collection_id) if request.collection_id else None
    paper_ids = await _paper_ids_for_collection(db, collection_id) if collection_id else None
    chunks = retrieve(
        request.query, top_k=request.top_k, collection_id=collection_id, paper_ids=paper_ids
    )
    generated = await asyncio.to_thread(generate_answer, request.query, chunks)
    titles = await _paper_titles(db, {c.paper_id for c in chunks})

    sources = [
        SourceChunk(
            paper_id=c.paper_id,
            paper_title=titles.get(c.paper_id),
            section_name=c.section_name,
            page_number=c.page_number,
            score=c.score,
            text=c.text,
        )
        for c in chunks
    ]

    return VanillaQueryResponse(
        answer=generated.text,
        sources=sources,
        latency_ms=int((time.monotonic() - start) * 1000),
        context_tokens=generated.context_tokens,
    )


async def _paper_titles(db: AsyncSession, paper_ids: set[str]) -> dict[str, str]:
    valid_ids = [uuid.UUID(pid) for pid in paper_ids if pid]
    if not valid_ids:
        return {}
    result = await db.execute(select(Paper.id, Paper.title).where(Paper.id.in_(valid_ids)))
    return {str(pid): title for pid, title in result.all()}
