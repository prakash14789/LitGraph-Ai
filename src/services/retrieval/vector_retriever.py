"""Vector seed retriever (RETRIEVAL-001) — the first step of GraphRAG's
hybrid retrieval. Embeds the query once, searches both Chroma collections,
and returns the combined "seed" identifiers RETRIEVAL-002's graph traversal
will start from.

Two independent seed types, kept separate rather than merged into one list
— RETRIEVAL-002 needs to treat them differently:
- Entity seeds carry a Neo4j elementId directly: graph_writer.py writes
  Chroma's entity_embeddings id as f"entity_{elementId}" (EXTRACT-004), so
  stripping that prefix is enough to seed a Cypher traversal — no second
  Neo4j round-trip needed just to resolve an id.
- Chunk seeds carry a Postgres paper_id, which is also the Neo4j Paper
  node's MERGE key (graph_writer.write_paper, §4.2) — equally
  directly seedable.

paper_ids is the deduplicated union of every paper touched by either seed
type: chunk seeds' own paper_id, plus each entity seed's source_papers
metadata (graph_writer.py tracks which papers reference a shared entity) —
satisfies the ticket's "same paper in both entity and chunk results counts
once" requirement without the caller having to do that bookkeeping itself.

Handles an empty graph (no entities extracted yet) with no special-casing:
Chroma's query() against an empty/missing-match collection returns empty
result lists, not an error, so entities naturally comes back `[]` and the
seed set silently falls back to chunks only — exactly the ticket's
acceptance criterion.

POLISH-005b — collection_id scoping, added 2026-08-15: chunk search takes a
direct Chroma `where` filter (embedding_storage.py stamps collection_id
into chunk metadata at write time). Entity search deliberately stays
unscoped here — entity_embeddings metadata never carries collection_id
(entity resolution merges the same shared entity across every paper/
collection, so tagging one node with a single collection_id would be
wrong), matching POLISH-005b's own recommended decision: entities stay
collection-agnostic, only paper/chunk provenance is scoped. An
out-of-collection entity seed isn't a correctness problem even though it's
not pre-filtered here — graph_retriever.py's own collection_id filter
prunes it downstream (as an orphan, once its edges to out-of-collection
papers are cut), the same way a real collection-agnostic shared entity
survives if it has even one in-collection connection.

P1.1 (2026-08-25) — per-paper diversity on both seed searches: entity_top_k/
vector_top_k are flat constants a query has no way to widen itself, and
unlike hybrid_scorer.py's/vanilla_rag/retriever.py's own per-paper-budget
fixes, this is the *first* pipeline stage — there's no known paper count or
paper list yet to scale a budget by (that's the whole thing being computed
here). Confirmed live: a "compare BERT, GPT-2, and XLNet" query dropped
GPT-2 from every downstream stage even though its Paper node exists in the
graph — traced to a GPT-2 Claim ranking #7 in the raw entity-seed pool,
just past the default top_k=5 cutoff (its chunk text, separately, doesn't
even place in the top 40 raw chunk results for this query — a real
distinct-topic case, not the same "confidence tie-break" shape as
hybrid_scorer.py's bug). Fixed by over-fetching a wider raw candidate pool,
then a round-robin pass by (best-guess) source paper before truncating to
top_k — discovers paper diversity from the pool itself rather than
requiring it as an input, so it works at this first stage without any
query-text parsing.
"""

from dataclasses import dataclass

from src.config import settings
from src.vectorstore.store import query_similar

# Same reasoning as vanilla_rag/retriever.py's MMR constants — local, not
# .env settings; not something a deployment would realistically want to
# tune independently of the underlying top_k values.
_SEED_OVERFETCH = 4  # raw pool fetched = top_k * this, before diversity pruning
_SEED_MAX_CANDIDATES = 60  # hard cap regardless of top_k, bounds query cost


@dataclass
class EntitySeed:
    node_id: str  # Neo4j elementId, parsed from the Chroma id
    entity_type: str
    canonical_name: str
    score: float  # cosine similarity (1 - Chroma's cosine distance) — higher is better


@dataclass
class ChunkSeed:
    paper_id: str
    text: str
    section_name: str
    score: float


@dataclass
class SeedResult:
    entities: list[EntitySeed]
    chunks: list[ChunkSeed]
    paper_ids: list[str]  # deduplicated — every paper touched by either seed type


def retrieve_seeds(
    query: str,
    entity_top_k: int | None = None,
    chunk_top_k: int | None = None,
    collection_id: str | None = None,
) -> SeedResult:
    entities, entity_source_papers = _search_entities(query, entity_top_k or settings.entity_top_k)
    chunks = _search_chunks(query, chunk_top_k or settings.vector_top_k, collection_id)

    paper_ids = {c.paper_id for c in chunks if c.paper_id} | entity_source_papers
    return SeedResult(entities=entities, chunks=chunks, paper_ids=sorted(paper_ids))


def _round_robin_by_key(items: list, key_fn, top_k: int) -> list:
    """Groups items (already best-first) by key_fn, preserving each group's
    internal order, then interleaves groups in first-appearance order —
    group A's best item, group B's best, group C's best, ..., then group
    A's 2nd-best, etc. A minority paper/entity that only cleared the raw
    over-fetch threshold once still gets a fair turn, instead of a
    dominant paper's many strong matches filling every slot before a
    weaker-but-genuinely-relevant one gets a look in."""
    groups: dict = {}
    order: list = []
    for item in items:
        key = key_fn(item)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(item)

    merged = []
    for rank in range(max((len(g) for g in groups.values()), default=0)):
        for key in order:
            if rank < len(groups[key]):
                merged.append(groups[key][rank])
                if len(merged) == top_k:
                    return merged
    return merged


def _search_entities(query: str, top_k: int) -> tuple[list[EntitySeed], set[str]]:
    """Returns the entity seeds, plus the union of every entity's
    source_papers metadata (graph_writer.py tracks which papers reference a
    shared entity) — feeds retrieve_seeds' deduplicated paper_ids without
    EntitySeed itself needing to carry that list."""
    fetch_k = min(top_k * _SEED_OVERFETCH, _SEED_MAX_CANDIDATES)
    fetch_k = max(fetch_k, top_k)
    result = query_similar(settings.chroma_collection_entities, query, top_k=fetch_k)

    ids = result["ids"][0] if result.get("ids") else []
    metadatas = result["metadatas"][0] if result.get("metadatas") else []
    distances = result["distances"][0] if result.get("distances") else []

    # (entity, first-source-paper) pairs — computed once per candidate, not
    # re-derived per lookup — then diversified by that key before dropping
    # the metadata. A shared/cross-paper entity's own paper list is already
    # ranked-by-relevance-adjacent in practice, so its first entry is a fine
    # proxy; an entity with no source_papers metadata at all (a data-quality
    # gap distinct from this fix — see graph_writer.py) keys on "" and
    # shares one bucket with any other such entity, rather than each
    # silently getting its own group.
    candidates = [
        (
            EntitySeed(
                node_id=chroma_id.removeprefix("entity_"),
                entity_type=meta.get("entity_type", ""),
                canonical_name=meta.get("canonical_name", ""),
                score=1 - dist,
            ),
            (meta.get("source_papers", "").split(",") or [""])[0],
        )
        for chroma_id, meta, dist in zip(ids, metadatas, distances, strict=True)
    ]
    entities = _round_robin_by_key(candidates, lambda pair: pair[1], top_k)
    entities = [seed for seed, _key in entities]
    source_papers = {p for meta in metadatas for p in meta.get("source_papers", "").split(",") if p}
    return entities, source_papers


def _search_chunks(query: str, top_k: int, collection_id: str | None = None) -> list[ChunkSeed]:
    where = {"collection_id": collection_id} if collection_id else None
    fetch_k = min(top_k * _SEED_OVERFETCH, _SEED_MAX_CANDIDATES)
    fetch_k = max(fetch_k, top_k)
    result = query_similar(settings.chroma_collection_chunks, query, top_k=fetch_k, where=where)

    documents = result["documents"][0] if result.get("documents") else []
    metadatas = result["metadatas"][0] if result.get("metadatas") else []
    distances = result["distances"][0] if result.get("distances") else []

    candidates = [
        ChunkSeed(
            paper_id=meta.get("paper_id", ""),
            text=doc,
            section_name=meta.get("section_name", ""),
            score=1 - dist,
        )
        for doc, meta, dist in zip(documents, metadatas, distances)
    ]
    return _round_robin_by_key(candidates, lambda c: c.paper_id, top_k)
