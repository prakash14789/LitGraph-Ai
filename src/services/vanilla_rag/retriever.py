"""Vector-only baseline retriever — embed query, search paper_chunks,
return top-K chunks with similarity scores. No graph traversal; this is
the system GraphRAG (Epic 3+) gets compared against."""

from dataclasses import dataclass

import numpy as np

from src.config import settings
from src.vectorstore.embedder import embed
from src.vectorstore.store import query_similar

# MMR-style diversity pass (P0.1, 2026-08-25) — local constants, not .env
# settings, same reasoning hybrid_scorer.py's _TYPE_PREFERENCE tie-break
# already uses: not something a deployment would realistically want to tune.
_MMR_OVERFETCH = 3  # candidates pulled = top_k * this, before diversity pruning
_MMR_MAX_CANDIDATES = 30  # hard cap regardless of top_k, bounds the extra embed() cost
_MMR_SIMILARITY_THRESHOLD = 0.93  # near-duplicate bar — high on purpose, only true dupes


@dataclass
class RetrievedChunk:
    text: str
    paper_id: str
    section_name: str
    page_number: int | None
    score: float  # cosine similarity (1 - Chroma's cosine distance) — higher is better


def retrieve(
    query: str,
    top_k: int | None = None,
    collection_id: str | None = None,
    paper_ids: list[str] | None = None,
) -> list[RetrievedChunk]:
    """collection_id (POLISH-005b) — chunks carry it directly in Chroma
    metadata (embedding_storage.py), so this is a straight `where` filter,
    unlike vector_retriever.py's entity search which has no such filter
    (see that module's own docstring for why).

    paper_ids (P0.1, 2026-08-25): same "one shared budget, N papers"
    problem hybrid_scorer.py's context_max_nodes had, but live-verified to
    need a different mechanism than that fix's — raising the shared top_k
    alone does NOT fix it here. Measured live: widening top_k 10->18 for a
    3-paper collection moved a starved paper from 1/10 to only 2/18 slots
    (10% -> 11%) — a global top-K-by-similarity ranking has no per-paper
    signal at all (unlike GraphRAG's graph-proximity term, which gives
    every 1-hop node equal footing regardless of raw text similarity), so
    a paper whose chunks are just less textually similar to the query's
    exact wording stays crowded out at any pool size, proportionally.
    Fixed instead with an actual per-paper quota: one Qdrant query per
    paper (top-K *within that paper's own chunks only*), round-robin
    merged — a paper's own best-matching chunk always gets a fair shot
    against another paper's, instead of competing in one global ranking.
    None (no collection scoped, or caller doesn't have the paper list)
    keeps the old single-query global-ranking behavior unchanged.

    Diversity: within whichever candidate pool the above produces, greedily
    drops near-duplicates (cosine >= 0.93 against an already-kept chunk)
    before truncating to top_k — chunking's own overlap window (INGEST-002)
    can otherwise let two adjacent chunks of the same paragraph both occupy
    a slot that could have gone to a different paper/section entirely.
    """
    effective_top_k = top_k or settings.vector_top_k
    if paper_ids:
        effective_top_k = max(
            effective_top_k,
            min(effective_top_k * 3, settings.chunks_per_paper * len(paper_ids)),
        )

    if paper_ids and len(paper_ids) > 1:
        candidates = _fetch_per_paper(query, paper_ids, collection_id, effective_top_k)
    else:
        where = {"collection_id": collection_id} if collection_id else None
        fetch_k = min(effective_top_k * _MMR_OVERFETCH, _MMR_MAX_CANDIDATES)
        fetch_k = max(fetch_k, effective_top_k)  # never fetch fewer than we need to return
        candidates = _run_query(query, fetch_k, where)

    return _mmr_select(candidates, effective_top_k)


def _fetch_per_paper(
    query: str, paper_ids: list[str], collection_id: str | None, top_k: int
) -> list[RetrievedChunk]:
    """One Qdrant query per paper (both fields are payload-indexed —
    store.py's _ensure_exists), each paper's chunks ranked only against
    each other, then round-robin merged by within-paper rank (every
    paper's #1 chunk first, then every paper's #2, ...) so an uneven
    top_k/paper_count split spreads fairly instead of always truncating
    the same paper's tail. Sequential, not concurrent — fine at the
    handful-of-papers-per-collection scale this app runs at; would want
    a thread pool if that profile ever changes."""
    per_paper_k = max(1, -(-top_k // len(paper_ids)))  # ceil division
    per_paper_lists = []
    for paper_id in paper_ids:
        where = {"paper_id": paper_id}
        if collection_id:
            where["collection_id"] = collection_id
        per_paper_lists.append(_run_query(query, per_paper_k, where))

    merged: list[RetrievedChunk] = []
    for rank in range(per_paper_k):
        for chunks in per_paper_lists:
            if rank < len(chunks):
                merged.append(chunks[rank])
    return merged


def _run_query(query: str, top_k: int, where: dict | None) -> list[RetrievedChunk]:
    result = query_similar(settings.chroma_collection_chunks, query, top_k=top_k, where=where)
    documents = result["documents"][0] if result.get("documents") else []
    metadatas = result["metadatas"][0] if result.get("metadatas") else []
    distances = result["distances"][0] if result.get("distances") else []
    return [
        RetrievedChunk(
            text=doc,
            paper_id=meta.get("paper_id", ""),
            section_name=meta.get("section_name", ""),
            page_number=meta.get("page_number"),
            score=1 - dist,
        )
        for doc, meta, dist in zip(documents, metadatas, distances)
    ]


def _mmr_select(candidates: list[RetrievedChunk], top_k: int) -> list[RetrievedChunk]:
    """Greedy diversity pass: walk candidates in the order they were
    assembled (best-first for a single query; paper-interleaved for the
    per-paper path), keep a candidate unless it's a near-duplicate of one
    already kept. Skips the embed() pass entirely when there's nothing to
    prune (fewer candidates than top_k, or top_k<=1)."""
    if len(candidates) <= top_k or top_k <= 1:
        return candidates[:top_k]

    vectors = np.array(embed([c.text for c in candidates]))
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    unit_vectors = vectors / norms

    kept: list[RetrievedChunk] = []
    kept_vectors: list[np.ndarray] = []
    for candidate, vec in zip(candidates, unit_vectors):
        if kept_vectors:
            max_sim = float(np.max(np.dot(np.array(kept_vectors), vec)))
            if max_sim >= _MMR_SIMILARITY_THRESHOLD:
                continue
        kept.append(candidate)
        kept_vectors.append(vec)
        if len(kept) == top_k:
            break

    # A near-duplicate-heavy candidate pool can legitimately run out before
    # filling top_k (every remaining candidate was too similar to something
    # already kept) — top up with the best-scored leftovers rather than
    # under-filling, same principle as GraphRAG's fix never shrinking below
    # its floor.
    if len(kept) < top_k:
        kept_ids = {id(c) for c in kept}
        for candidate in candidates:
            if id(candidate) not in kept_ids:
                kept.append(candidate)
                if len(kept) == top_k:
                    break
    return kept
