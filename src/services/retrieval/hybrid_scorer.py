"""Hybrid scorer (RETRIEVAL-003) — the third step of GraphRAG's hybrid
retrieval. Combines RETRIEVAL-002's subgraph with RETRIEVAL-001's vector
similarity scores into one ranked node list, per the ticket's formula:

    score = alpha * vector_similarity + beta * (1 / graph_distance)
            + gamma * avg_edge_confidence

Three signals, computed per node:
- vector_similarity: an entity seed's own score (RETRIEVAL-001 already
  searched entity_embeddings against the query) if this node IS one, else
  the best-matching chunk's score for any Paper node whose paper_id
  property matches a ChunkSeed's paper_id (the paper was seeded because a
  chunk from it matched the query, so that chunk's score is the paper's
  best available similarity evidence). Anything reached purely by
  traversal — no direct vector match — gets 0.0; graph proximity and edge
  confidence are its only signals.
- graph_distance: BFS hop count from the nearest seed, over the subgraph's
  own edges treated as undirected (matches how graph_retriever's traversal
  pattern itself is direction-agnostic). Seeds are distance 0, which the
  ticket's literal `1/graph_distance` can't express — clamped to distance 1
  instead of dividing by zero, so a seed gets this term's max value (1)
  rather than crashing.
- avg_edge_confidence: mean `confidence` property (0.0 for edges that don't
  carry one, e.g. AUTHORED_BY — same coalesce graph_retriever's own query
  uses) over every edge in the subgraph incident to this node.

Every node in a Subgraph is reachable from some seed by construction
(graph_retriever only ever admits a node via an edge on the seeded
traversal), so an unreached node during BFS shouldn't happen — handled
defensively anyway (0.0 graph-distance term) rather than assumed away.

Tie-break: entity type preference (Methods > Papers > Datasets, per the
ticket; anything else — Author, Metric, Claim — sorts after all three).
"""

from collections import deque
from dataclasses import dataclass
from difflib import SequenceMatcher

import numpy as np

from src.config import settings
from src.services.retrieval.graph_retriever import GraphEdge, GraphNode, Subgraph
from src.services.retrieval.vector_retriever import SeedResult
from src.vectorstore.embedder import embed

# Ticket-literal tie-break order. Labels not listed here (Author, Metric,
# Claim) sort after all three.
_TYPE_PREFERENCE = {"Method": 0, "Paper": 1, "Dataset": 2}
_TYPE_PREFERENCE_DEFAULT = len(_TYPE_PREFERENCE)


@dataclass
class ScoredNode:
    node: GraphNode
    score: float
    vector_similarity: float
    graph_distance: int | None  # None only if somehow unreached by BFS (see module docstring)
    avg_edge_confidence: float


@dataclass
class RankedSubgraph:
    nodes: list[ScoredNode]  # top-K, ranked by score descending
    edges: list[GraphEdge]  # only edges connecting two nodes both in `nodes`


def score_subgraph(
    subgraph: Subgraph,
    seeds: SeedResult,
    query: str | None = None,
    top_k: int | None = None,
    alpha: float | None = None,
    beta: float | None = None,
    gamma: float | None = None,
) -> RankedSubgraph:
    alpha = settings.hybrid_alpha if alpha is None else alpha
    beta = settings.hybrid_beta if beta is None else beta
    gamma = settings.hybrid_gamma if gamma is None else gamma
    top_k = top_k or settings.context_max_nodes
    # See context_nodes_per_paper's docstring (config.py) — scales the cut
    # with how many distinct papers retrieval actually touched, floor at
    # the configured top_k, capped at 3x.
    top_k = max(top_k, min(top_k * 3, settings.context_nodes_per_paper * len(seeds.paper_ids)))

    distances = _bfs_distances(subgraph.edges, set(subgraph.seed_ids))
    similarities = _vector_similarities(subgraph.nodes, seeds, query)

    scored = []
    for node in subgraph.nodes:
        distance = distances.get(node.node_id)
        graph_term = 1 / max(distance, 1) if distance is not None else 0.0
        scored.append(
            ScoredNode(
                node=node,
                score=(
                    alpha * similarities.get(node.node_id, 0.0)
                    + beta * graph_term
                    + gamma * _avg_confidence(node.node_id, subgraph.edges)
                ),
                vector_similarity=similarities.get(node.node_id, 0.0),
                graph_distance=distance,
                avg_edge_confidence=_avg_confidence(node.node_id, subgraph.edges),
            )
        )

    scored.sort(key=lambda s: (-s.score, _type_rank(s.node.labels)))
    top = _dedupe_near_duplicates(scored, top_k)

    kept_ids = {s.node.node_id for s in top}
    kept_edges = [e for e in subgraph.edges if e.source_id in kept_ids and e.target_id in kept_ids]
    return RankedSubgraph(nodes=top, edges=kept_edges)


# P1.3, 2026-08-25: near-duplicate suppression, distinct from Fix 1's
# query-relevance embeddings above. difflib, not another embed() pass — the
# duplicates actually observed live were near-identical *text* (multiple
# worded variants of "BERT advances the state of the art for eleven NLP
# tasks", differing only in trailing punctuation/whitespace from repeated
# extraction across sections), which a cheap string-similarity check
# catches directly; a second embedding pass over the same signal would be
# more code for no better an answer to the actual observed failure shape.
_DEDUPE_SIMILARITY_THRESHOLD = 0.90


def _dedupe_near_duplicates(scored: list[ScoredNode], top_k: int) -> list[ScoredNode]:
    """Walks the already best-first list, keeping a node unless its text is
    a near-duplicate of one already kept — so near-identical claims don't
    both occupy a slot that could have gone to a distinct fact. Skips the
    comparison pass entirely when there's nothing to prune."""
    if len(scored) <= top_k:
        return scored[:top_k]

    kept: list[ScoredNode] = []
    kept_texts: list[str] = []
    for candidate in scored:
        text = _dedupe_text(candidate.node)
        if text and any(
            SequenceMatcher(None, text, k).ratio() >= _DEDUPE_SIMILARITY_THRESHOLD
            for k in kept_texts
        ):
            continue
        kept.append(candidate)
        kept_texts.append(text)
        if len(kept) == top_k:
            return kept

    # Same top-up backstop as vanilla_rag/retriever.py's MMR pass — a
    # duplicate-heavy candidate pool can run out before filling top_k.
    kept_ids = {s.node.node_id for s in kept}
    for candidate in scored:
        if candidate.node.node_id not in kept_ids:
            kept.append(candidate)
            if len(kept) == top_k:
                break
    return kept


def _dedupe_text(node: GraphNode) -> str:
    props = node.properties
    raw = props.get("text") or props.get("canonical_name") or props.get("title") or ""
    return " ".join(raw.lower().split())


def _bfs_distances(edges: list[GraphEdge], seed_ids: set[str]) -> dict[str, int]:
    adjacency: dict[str, set[str]] = {}
    for e in edges:
        adjacency.setdefault(e.source_id, set()).add(e.target_id)
        adjacency.setdefault(e.target_id, set()).add(e.source_id)

    distances = {sid: 0 for sid in seed_ids if sid in adjacency}
    queue = deque(distances.keys())
    while queue:
        current = queue.popleft()
        for neighbor in adjacency.get(current, ()):
            if neighbor not in distances:
                distances[neighbor] = distances[current] + 1
                queue.append(neighbor)
    return distances


def _avg_confidence(node_id: str, edges: list[GraphEdge]) -> float:
    incident = [
        e.properties.get("confidence", 0.0)
        for e in edges
        if e.source_id == node_id or e.target_id == node_id
    ]
    return sum(incident) / len(incident) if incident else 0.0


def _vector_similarities(
    nodes: list[GraphNode], seeds: SeedResult, query: str | None
) -> dict[str, float]:
    """Live finding 2026-08-25 (multi-entity comparison eval): every node
    reached only by graph traversal — not itself an entity seed, not a Paper
    riding a chunk-seed match — used to fall straight to 0.0 here, no matter
    how relevant its own text actually is to the query. Harmless for a
    single-topic question (one paper dominates the subgraph either way), but
    for an N-paper comparison the top_k cut is shared across every paper's
    Method/Dataset/Claim nodes, all reached at the same 1-hop distance with
    similarly-high extraction confidence — so with zero relevance signal
    between them, the cut degenerates into "whichever facts happened to be
    extracted with the highest confidence," regardless of topical relevance.
    Confirmed live: a genuinely on-topic ALBERT throughput-tradeoff claim
    (confidence 0.91) lost its top-20 slot to three irrelevant prior-work
    citations (Maskgan/Glove/U-net, confidence 1.0) — rank #62 of 200 purely
    on that tie-break, even though its own embedding is *more* similar to
    the query than any of those. Query embeds against the entity/claim
    embeddings the ingestion pipeline already writes for every node (same
    model, same vector space as the entity-seed scores above) — no new
    embedding source, just applying the one that already exists to nodes
    that were previously skipped because they weren't a top-K seed
    themselves. `query=None` (tests, or a caller with no query string) keeps
    the old zero-fill behavior — this is an additive signal, not a
    replacement for the seed/chunk lookups above."""
    similarities = {e.node_id: e.score for e in seeds.entities}

    best_chunk_score_by_paper: dict[str, float] = {}
    for c in seeds.chunks:
        if c.paper_id:
            best_chunk_score_by_paper[c.paper_id] = max(
                best_chunk_score_by_paper.get(c.paper_id, 0.0), c.score
            )

    remaining: list[GraphNode] = []
    for node in nodes:
        if node.node_id in similarities:
            continue
        if "Paper" in node.labels:
            paper_id = node.properties.get("paper_id")
            if paper_id in best_chunk_score_by_paper:
                similarities[node.node_id] = best_chunk_score_by_paper[paper_id]
                continue
        remaining.append(node)

    if query and remaining:
        vectors = embed([query, *[_node_text(n) for n in remaining]])
        query_vec, node_vecs = np.array(vectors[0]), vectors[1:]
        for node, vec in zip(remaining, node_vecs, strict=True):
            similarities[node.node_id] = _cosine(query_vec, np.array(vec))

    return similarities


def _node_text(node: GraphNode) -> str:
    """Same field-priority as context_builder._display_name — the text
    that best represents this node for embedding purposes."""
    props = node.properties
    return (
        props.get("canonical_name")
        or props.get("name")
        or props.get("text")
        or props.get("title")
        or node.node_id
    )


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    denom = np.linalg.norm(a) * np.linalg.norm(b)
    return float(np.dot(a, b) / denom) if denom else 0.0


def _type_rank(labels: list[str]) -> int:
    ranks = [_TYPE_PREFERENCE.get(label, _TYPE_PREFERENCE_DEFAULT) for label in labels]
    return min(ranks) if ranks else _TYPE_PREFERENCE_DEFAULT
