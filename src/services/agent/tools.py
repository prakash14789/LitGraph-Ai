"""LangGraph tool wrapping the existing hybrid-retrieval pipeline as ONE
call — see the implementation plan's §1: hybrid_scorer.score_subgraph
combines vector similarity + graph distance + edge confidence into one
ranked result on purpose, so splitting this into separate vector-search /
graph-traverse tools an LLM picks between would mean either reimplementing
that combination as prompt-level reasoning, or risking the agent skipping
one signal a query actually needed (this session's own ELECTRA-vs-RoBERTa
testing needed both graph relationships and chunk quotes together).

Every function called here is imported and used exactly as-is — none of
vector_retriever.py/graph_retriever.py/hybrid_scorer.py/context_builder.py
are modified. Same call sequence src/api/routes/query.py's
_query_graphrag_impl already uses, just invoked from the agent graph
instead of that route.
"""

from dataclasses import dataclass

from src.services.retrieval.context_builder import build_context
from src.services.retrieval.graph_retriever import retrieve_subgraph
from src.services.retrieval.hybrid_scorer import RankedSubgraph, score_subgraph
from src.services.retrieval.vector_retriever import SeedResult, retrieve_seeds


@dataclass
class SearchResult:
    """Everything the agent graph's generate step + the route's response
    schema need: the LLM-facing context text, plus the same ranked-subgraph
    data query.py's _to_subgraph_schema/_build_citations already know how
    to turn into a QueryResponse-shaped payload."""

    context_text: str
    context_tokens: int
    context_truncated: bool
    ranked: RankedSubgraph
    seeds: SeedResult
    graph_nodes_count: int  # raw (pre-ranking) subgraph size, for RetrievalStats parity


async def search_knowledge_graph(
    query: str,
    collection_id: str | None = None,
    top_k: int | None = None,
    hops: int | None = None,
) -> SearchResult:
    """The agent's one retrieval tool. Runs the full existing hybrid
    pipeline: vector seeds -> graph traversal -> hybrid scoring -> context
    assembly. Returns the ranked subgraph + seeds too (not just prompt
    text) so the caller can build citations/retrieved_subgraph the same
    way query.py already does, without re-deriving them."""
    seeds = retrieve_seeds(query, collection_id=collection_id)
    subgraph = await retrieve_subgraph(seeds, hops=hops, collection_id=collection_id)
    ranked = score_subgraph(subgraph, seeds, query=query, top_k=top_k)
    context = build_context(ranked, seeds)
    return SearchResult(
        context_text=context.text,
        context_tokens=context.token_count,
        context_truncated=context.truncated,
        ranked=ranked,
        seeds=seeds,
        graph_nodes_count=len(subgraph.nodes),
    )
