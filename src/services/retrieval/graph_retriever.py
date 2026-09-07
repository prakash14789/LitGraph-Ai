"""Graph traversal retriever (RETRIEVAL-002) — the second step of GraphRAG's
hybrid retrieval. Takes RETRIEVAL-001's SeedResult and expands it N hops
outward in Neo4j, returning the raw subgraph RETRIEVAL-003's hybrid scorer
will rank.

Seed resolution: EntitySeed.node_id is already a Neo4j elementId (see
vector_retriever.py), used directly. ChunkSeed/SeedResult.paper_ids are
Postgres paper_id strings (the Paper node's MERGE key, not its elementId —
graph_writer.write_paper), so those need one lookup to become elementIds
before they can seed a traversal. Both seed types land in the same elementId
space, so the actual traversal query doesn't need to care which kind a given
seed came from.

Relationship-type filtering is done the same way label filtering is done
elsewhere in this codebase (queries.py's own docstring, graph_writer.py's
_MERGE_NODE/_CREATE_REL templates): Cypher can't parameterize a type/label
inside a pattern, so it's interpolated — safe here because relationship_types
is checked against _KNOWN_REL_TYPES (the fixed set graph_writer.py/
pipeline.py ever actually write) before it touches the query string, same as
those templates only ever interpolate our own fixed label set, never
caller-controlled text.

Node-type filtering, by contrast, is done in Python after the fetch, not in
Cypher: it only prunes newly-discovered nodes (seeds always survive the
filter — they were already judged relevant by RETRIEVAL-001's vector
search), which is simpler to express as a post-filter than as another
interpolated clause stacked on top of the hop/type one.

Capping at max_nodes: the Cypher query already orders rows by edge
confidence (AUTHORED_BY has none, so it naturally sorts last) and caps the
row count fetched (_ROW_FETCH_LIMIT) so a pathological graph can't make the
query itself slow. The final 200-node cap is then applied greedily in
Python over that pre-sorted list: keep an edge if both its endpoints are
already in or it still fits under the budget, skip it otherwise — an edge
later in the (lower-confidence) list can still be kept if it only touches
nodes already admitted, which is exactly "take highest-confidence edges
first" without needing a second Cypher round-trip.
"""

import re
from dataclasses import dataclass

from src.config import settings
from src.graph.connection import get_driver
from src.services.retrieval.query_intent import classify_intent
from src.services.retrieval.vector_retriever import SeedResult

# The only relationship types graph_writer.py/pipeline.py ever actually
# write (AUTHORED_BY: write_authors; REPORTS_RESULT: synthesized from claims;
# the rest: relation_extractor's kept _INTRA_TYPES/_CROSS_TYPES, minus
# pipeline.py's _SKIPPED_RELATION_TYPES which are never written). Used to
# validate relationship_types before it's interpolated into a query string.
_KNOWN_REL_TYPES = {
    "AUTHORED_BY",
    "USES_METHOD",
    "EVALUATES_ON",
    "TRAINED_ON",
    "INTRODUCES",
    "DISTILLED_FROM",
    "REPORTS_RESULT",
    "EXTENDS",
    "OUTPERFORMS",
}
_MAX_NODES = 200  # ticket-literal cap
_ROW_FETCH_LIMIT = 2000  # bounds query cost on a pathologically dense graph

_TRAVERSE = """
MATCH (seed)-[rel{type_filter}*1..{hops}]-(n)
WHERE elementId(seed) IN $seed_ids
UNWIND rel AS r
WITH DISTINCT r, startNode(r) AS a, endNode(r) AS b
RETURN elementId(a) AS a_id, labels(a) AS a_labels, properties(a) AS a_props,
       elementId(b) AS b_id, labels(b) AS b_labels, properties(b) AS b_props,
       type(r) AS rel_type, properties(r) AS rel_props
ORDER BY coalesce(r.confidence, 0.0) DESC
LIMIT $row_limit
"""
_PAPER_ELEMENT_IDS = "MATCH (p:Paper) WHERE p.paper_id IN $paper_ids RETURN elementId(p) AS id"
_PAPER_ELEMENT_IDS_SCOPED = (
    "MATCH (p:Paper) WHERE p.paper_id IN $paper_ids AND p.collection_id = $collection_id "
    "RETURN elementId(p) AS id"
)


@dataclass
class GraphNode:
    node_id: str  # elementId
    labels: list[str]
    properties: dict


@dataclass
class GraphEdge:
    source_id: str
    target_id: str
    rel_type: str
    properties: dict


@dataclass
class Subgraph:
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    seed_ids: list[str]  # resolved elementIds actually used to seed the traversal — RETRIEVAL-003
    # needs these back (as its BFS distance-0 anchors) without re-running the paper_id lookup itself
    # Enumerative-query fields (retrieve_exhaustive) — defaulted so every
    # existing Subgraph(...) construction site (all keyword-args already)
    # stays valid untouched. complete=False only when an exhaustive
    # traversal's own safety cap (_EXHAUSTIVE_CAP) actually had to trim
    # results; total_available then carries the true edge count so a
    # caller can report "showing N of total" instead of silently dropping
    # the rest — see this module's retrieve_exhaustive docstring.
    complete: bool = True
    total_available: int | None = None


async def retrieve_subgraph(
    seeds: SeedResult,
    hops: int | None = None,
    relationship_types: list[str] | None = None,
    entity_types: list[str] | None = None,
    max_nodes: int = _MAX_NODES,
    collection_id: str | None = None,
) -> Subgraph:
    """collection_id (POLISH-005b) — post-filter, not a traversal-time Cypher
    clause: traversal starts from arbitrary entity seeds (Method/Dataset/...),
    which are collection-agnostic by design (see vector_retriever.py's own
    docstring), so there's no single collection to filter the MATCH by up
    front. Applied after the fact instead, see _filter_by_collection."""
    hops = max(1, min(4, hops or settings.graph_traversal_hops))
    seed_ids = await _resolve_seed_ids(seeds, collection_id)
    if not seed_ids:
        return Subgraph(nodes=[], edges=[], seed_ids=[])

    type_filter = ""
    if relationship_types is not None:
        valid_types = _KNOWN_REL_TYPES & set(relationship_types)
        if not valid_types:  # every requested type was unknown/invalid — match nothing
            return Subgraph(nodes=[], edges=[], seed_ids=seed_ids)
        type_filter = ":" + "|".join(sorted(valid_types))

    driver = get_driver()
    async with driver.session() as session:
        result = await session.run(
            _TRAVERSE.format(type_filter=type_filter, hops=hops),
            seed_ids=seed_ids,
            row_limit=_ROW_FETCH_LIMIT,
        )
        rows = [record async for record in result]

    # Live finding 2026-08-20: the 200-node cap used to apply BEFORE the
    # collection filter - out-of-collection nodes (reachable from a shared
    # entity, or from an out-of-collection paper_id that leaked into the
    # seed list, see vector_retriever.py's own fix) could consume cap
    # budget that genuinely in-collection nodes then lost out on, making a
    # scoped query's retrieval silently incomplete. Filter first, cap last,
    # so a trim only ever removes lower-confidence *in-scope* material.
    subgraph = _build_subgraph(rows, entity_types, seed_ids)
    if collection_id is not None:
        subgraph = _filter_by_collection(subgraph, collection_id)
    return _cap_nodes(subgraph, max_nodes)


# --- Enumerative/completeness queries (see query_intent.py's own docstring
# for the root cause this branch exists to fix) -----------------------------

_EXHAUSTIVE_CAP = 200  # same order as _MAX_NODES above — a real paper's own
# direct edges essentially never approach this (the live DeBERTa case that
# motivated this had 7). Reported honestly via Subgraph.complete/
# total_available if a query ever does hit it, never silently dropped —
# that silent drop is exactly the bug this function replaces.

# Paper/Method/Dataset only — an enumerative query's anchor is a paper or a
# named method/dataset, never a single Author or Claim sentence.
_ANCHOR_FULLTEXT_INDEXES = ["paper_search", "method_search", "dataset_search"]

# ponytail: capitalized/acronym-shaped tokens as fulltext search terms, not
# real NER. Good enough for this domain — paper/method/dataset names here
# are essentially always capitalized ("DeBERTa", "BERT", "GPT-2", "T5") —
# and side-steps two real problems a raw natural-language query would hit:
# Lucene's default query parser choking on punctuation ("DeBERTa's"), and
# short proper nouns scoring poorly by design against a full-sentence query
# under fulltext relevance the same way they do under cosine similarity
# (see query_intent.py's docstring for that live measurement). Revisit if a
# lowercase-named entity ever needs enumerative support.
_ANCHOR_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9\-]{1,}")
_ANCHOR_STOPWORDS = {
    "what",
    "which",
    "how",
    "many",
    "does",
    "do",
    "is",
    "are",
    "the",
    "a",
    "an",
    "of",
    "in",
    "on",
    "for",
    "that",
    "this",
    "list",
    "all",
    "every",
    "enumerate",
    "use",
    "uses",
    "used",
    "paper",
    "papers",
    "and",
    "or",
    "to",
    "from",
    "with",
}


def _fulltext_terms(query: str) -> str:
    tokens = [t for t in _ANCHOR_TOKEN_RE.findall(query) if t.lower() not in _ANCHOR_STOPWORDS]
    return " OR ".join(tokens) if tokens else query


async def resolve_anchor_entities(query: str) -> list[str]:
    """Fulltext name match — same db.index.fulltext.queryNodes mechanism
    GET /graph/search already uses (src/api/routes/graph.py) — to find the
    specific node an enumerative query names, e.g. "DeBERTa" in "what
    methods does DeBERTa use" should resolve deterministically to the
    DeBERTa Paper node. Literal term matching, not embedding cosine
    similarity: see query_intent.py's docstring for why the latter is the
    wrong tool for a short proper noun.

    Paper index checked first, not highest-score-wins-across-all-indexes:
    live finding building this — "DeBERTa" fulltext-matches BOTH the Paper
    node AND a same-named Method node (the paper's own eponymous
    technique, a real and unremarkable extraction artifact), and Lucene
    scores the Method match *higher* (a near-exact match on a two-word
    document outscores the same term inside a long title). Taking the raw
    max picked the Method node — which has zero of its own outgoing
    USES_METHOD/EVALUATES_ON/etc. edges, since every relation type here
    except EXTENDS/OUTPERFORMS/DISTILLED_FROM always sources *from* a
    Paper (context_builder.py's own docstring: "Paper is always the
    source per relation_extractor.py's prompt contract") — the exhaustive
    traversal then correctly found nothing to traverse. Paper is the
    right default anchor for this domain's enumerative questions; method_/
    dataset_search are the fallback only when no paper matches at all.

    Returns at most one anchor — good enough for "what does X use" shaped
    questions; a genuinely multi-anchor enumerative question ("what do
    BERT and RoBERTa have in common") isn't attempted here and falls back
    to the existing top-k path (see retrieve_subgraph_for_query)."""
    terms = _fulltext_terms(query)
    driver = get_driver()
    async with driver.session() as session:
        for (
            index
        ) in _ANCHOR_FULLTEXT_INDEXES:  # ["paper_search", "method_search", "dataset_search"]
            result = await session.run(
                "CALL db.index.fulltext.queryNodes($index_name, $q) YIELD node, score "
                "RETURN elementId(node) AS id, score ORDER BY score DESC LIMIT 1",
                index_name=index,
                q=terms,
            )
            row = await result.single()
            if row:
                return [row["id"]]
    return []


_EXHAUSTIVE_TRAVERSE = """
MATCH (anchor)-[rel{type_filter}]-(n)
WHERE elementId(anchor) IN $anchor_ids
WITH DISTINCT rel, startNode(rel) AS a, endNode(rel) AS b
RETURN elementId(a) AS a_id, labels(a) AS a_labels, properties(a) AS a_props,
       elementId(b) AS b_id, labels(b) AS b_labels, properties(b) AS b_props,
       type(rel) AS rel_type, properties(rel) AS rel_props
ORDER BY coalesce(rel.confidence, 0.0) DESC
LIMIT $cap
"""
_EXHAUSTIVE_COUNT = """
MATCH (anchor)-[rel{type_filter}]-(n)
WHERE elementId(anchor) IN $anchor_ids
RETURN count(rel) AS total
"""


async def retrieve_exhaustive(
    anchor_ids: list[str],
    relation_types: list[str] | None,
    collection_id: str | None = None,
    cap: int = _EXHAUSTIVE_CAP,
) -> Subgraph:
    """The enumerative-query counterpart to retrieve_subgraph: every direct
    edge of the given type(s) from the anchor node(s), full stop — no
    similarity ranking, no top-k cut. Only capped for genuine safety
    (a pathological anchor with thousands of edges), and that cap is
    reported via Subgraph.complete/total_available rather than silently
    applied, per this module's own docstring on why silent truncation is
    exactly the bug being fixed here."""
    type_filter = ""
    if relation_types is not None:
        valid_types = _KNOWN_REL_TYPES & set(relation_types)
        if not valid_types:
            return Subgraph(nodes=[], edges=[], seed_ids=anchor_ids)
        type_filter = ":" + "|".join(sorted(valid_types))

    driver = get_driver()
    async with driver.session() as session:
        count_result = await session.run(
            _EXHAUSTIVE_COUNT.format(type_filter=type_filter), anchor_ids=anchor_ids
        )
        count_row = await count_result.single()
        total = count_row["total"] if count_row else 0

        result = await session.run(
            _EXHAUSTIVE_TRAVERSE.format(type_filter=type_filter), anchor_ids=anchor_ids, cap=cap
        )
        rows = [record async for record in result]

    subgraph = _build_subgraph(rows, None, anchor_ids)
    if collection_id is not None:
        subgraph = _filter_by_collection(subgraph, collection_id)
    subgraph.complete = total <= cap
    subgraph.total_available = total if not subgraph.complete else None
    return subgraph


@dataclass
class RetrievalPlan:
    subgraph: Subgraph
    # Possibly narrower than the `seeds` passed in — see
    # _scope_chunks_to_anchor. Callers should use THIS, not their own
    # original seeds, for the downstream score_subgraph/build_context calls.
    seeds: SeedResult
    enumerative: bool  # True only when the exhaustive path was actually taken
    edges_available: int | None  # true total when the exhaustive cap was hit


async def retrieve_subgraph_for_query(
    query: str,
    seeds: SeedResult,
    hops: int | None = None,
    collection_id: str | None = None,
) -> RetrievalPlan:
    """One shared entry point for both callers of the retrieval pipeline
    (api/routes/query.py's _query_graphrag_impl, services/agent/tools.py's
    search_knowledge_graph) — classifies intent once and branches, so the
    enumerative fix lives in exactly one place rather than being
    copy-pasted into both callers. Falls back to the existing top-k
    traversal whenever the enumerative path can't resolve a confident
    anchor (query_intent didn't fire, or resolve_anchor_entities found
    nothing) — every non-matching query is byte-for-byte the prior
    behavior, unchanged."""
    intent = classify_intent(query)
    if intent.enumerative:
        anchor_ids = await resolve_anchor_entities(query)
        if anchor_ids:
            subgraph = await retrieve_exhaustive(
                anchor_ids, intent.relation_types, collection_id=collection_id
            )
            return RetrievalPlan(
                subgraph=subgraph,
                seeds=_scope_chunks_to_anchor(seeds, subgraph),
                enumerative=True,
                edges_available=subgraph.total_available,
            )

    subgraph = await retrieve_subgraph(seeds, hops=hops, collection_id=collection_id)
    return RetrievalPlan(subgraph=subgraph, seeds=seeds, enumerative=False, edges_available=None)


def _scope_chunks_to_anchor(seeds: SeedResult, subgraph: Subgraph) -> SeedResult:
    """Audit finding: the exhaustive path's ENTITIES/RELATIONSHIPS sections
    are correctly scoped to the resolved anchor, but RELEVANT TEXT CHUNKS
    still came from the original *unscoped* global chunk search — live
    example, DeBERTa's USES_METHOD question pulled in chunks from CKD-
    classification and N-BEATS papers as pure noise alongside the now-
    complete edge list. Filters seeds.chunks down to whichever paper_id(s)
    actually appear as Paper nodes in the exhaustive subgraph — no new
    Qdrant query, reuses what retrieve_seeds() already fetched.

    Deliberately keyed on "every Paper node present in the subgraph", not
    "the anchor's own paper_id": the anchor itself isn't always a Paper —
    resolve_anchor_entities() falls back to method_/dataset_search, so
    "which papers use BERT?" anchors on the BERT *Method* node, and the
    subgraph then legitimately contains every Paper connected to it via
    USES_METHOD. Scoping to "the anchor's paper_id" would have silently
    zeroed out chunks entirely for that shape (the anchor has none) or,
    worse, wrongly narrowed a genuinely cross-paper question to one paper.
    Scoping to every represented Paper node handles both shapes correctly
    without special-casing which kind of node the anchor turned out to be.

    Falls back to the original unscoped chunk list if no Paper node is
    present or filtering would leave zero chunks — some grounding beats
    none for what is only ever supplementary to the already-complete
    ENTITIES/RELATIONSHIPS sections for this query shape."""
    anchor_paper_ids = {
        n.properties.get("paper_id")
        for n in subgraph.nodes
        if "Paper" in n.labels and n.properties.get("paper_id")
    }
    if not anchor_paper_ids:
        return seeds
    scoped_chunks = [c for c in seeds.chunks if c.paper_id in anchor_paper_ids]
    if not scoped_chunks:
        return seeds
    return SeedResult(entities=seeds.entities, chunks=scoped_chunks, paper_ids=seeds.paper_ids)


async def resolve_collection_paper_seed_ids(collection_id: str) -> list[str]:
    """elementIds of every Paper node tagged with this collection_id — GRAPH-
    001/003's whole-graph snapshot uses these as traversal seeds instead of
    an unscoped MATCH (n) when a collection filter is active (see routes/
    graph.py), the same seed shape EntitySeed.node_id already is."""
    driver = get_driver()
    async with driver.session() as session:
        result = await session.run(
            "MATCH (p:Paper {collection_id: $collection_id}) RETURN elementId(p) AS id",
            collection_id=collection_id,
        )
        return [record["id"] async for record in result]


def _filter_by_collection(subgraph: Subgraph, collection_id: str) -> Subgraph:
    """Drops every Paper node whose collection_id doesn't match (untagged
    papers included — "scoped to collection A" means only A, not A-plus-
    ungrouped), then drops edges touching a dropped Paper, then drops any
    non-Paper node left with zero edges. A shared entity (Method/Dataset/...,
    deliberately never tagged — see this module's/vector_retriever.py's own
    docstrings) survives exactly when it still has at least one edge to an
    in-collection paper, which is POLISH-005b's own recommended shared-
    entity behavior (decision (a): collection-agnostic, provenance-scoped)
    falling out of a plain graph prune rather than needing its own rule.

    Claim nodes get the same treatment, explicitly — live finding
    2026-08-20: unlike Method/Dataset (only ever reachable *through* a
    Paper edge, so the connectivity prune above already catches them),
    a Claim can independently be a traversal seed in its own right (it's
    embedded in Chroma same as any named entity — see graph_writer.py's
    write_claim), so it can survive with an edge to some *other* node
    while its own source_paper_id points at an out-of-collection paper —
    a different collection's claim text leaking straight into a scoped
    query's context. Checked against the source_paper_id *property*
    (a Postgres paper_id, the Paper node's own MERGE key), not an
    elementId — the two id spaces are different and not interchangeable.
    Single pass, not iterative — Paper/Claim are the only labels this
    module ever writes with paper provenance, so nothing further
    downstream needs a second pass to notice a drop."""
    keep_paper_ids = {
        n.node_id
        for n in subgraph.nodes
        if "Paper" in n.labels and n.properties.get("collection_id") == collection_id
    }
    drop_paper_ids = {n.node_id for n in subgraph.nodes if "Paper" in n.labels} - keep_paper_ids
    in_collection_paper_ids = {
        n.properties.get("paper_id") for n in subgraph.nodes if n.node_id in keep_paper_ids
    }
    drop_claim_ids = {
        n.node_id
        for n in subgraph.nodes
        if "Claim" in n.labels
        and n.properties.get("source_paper_id") not in in_collection_paper_ids
    }
    drop_ids = drop_paper_ids | drop_claim_ids
    if not drop_ids:
        return subgraph

    edges = [
        e for e in subgraph.edges if e.source_id not in drop_ids and e.target_id not in drop_ids
    ]
    connected_ids = {e.source_id for e in edges} | {e.target_id for e in edges}
    nodes = [
        n
        for n in subgraph.nodes
        if n.node_id not in drop_ids and (n.node_id in connected_ids or n.node_id in keep_paper_ids)
    ]
    seed_ids = [s for s in subgraph.seed_ids if s not in drop_ids]
    return Subgraph(nodes=nodes, edges=edges, seed_ids=seed_ids)


async def _resolve_seed_ids(seeds: SeedResult, collection_id: str | None = None) -> list[str]:
    """Entity seeds already carry an elementId — left unscoped even when
    collection_id is set, matching vector_retriever.py's own documented
    tradeoff (a real shared entity is collection-agnostic by design).

    Paper seeds carry a Postgres paper_id and need one lookup to become the
    Paper node's elementId. Live finding 2026-08-20: SeedResult.paper_ids is
    a merge of chunk-derived ids (already collection-scoped — _search_chunks
    applies the Chroma where-filter) AND entity-derived ids from a shared
    entity's source_papers metadata (deliberately NOT collection-scoped,
    same tradeoff as above) — that second half could pull a genuinely
    out-of-collection paper in as a full traversal SEED, not just a leaf
    node one hop away, handing it the same standing as an in-collection one
    (seeds skip the entity_types filter entirely) and letting its whole
    local neighborhood compete for the node cap. Scoped here rather than
    where paper_ids is built (vector_retriever.py is deliberately DB-free,
    no way for it to know collection membership) — filtering the *merged*
    list against collection_id is safe either way, since the chunk-derived
    half is already in-collection by construction and this only ever
    narrows, never wrongly drops, that half."""
    seed_ids = [e.node_id for e in seeds.entities]
    if not seeds.paper_ids:
        return seed_ids

    driver = get_driver()
    async with driver.session() as session:
        if collection_id is not None:
            result = await session.run(
                _PAPER_ELEMENT_IDS_SCOPED,
                paper_ids=list(seeds.paper_ids),
                collection_id=collection_id,
            )
        else:
            result = await session.run(_PAPER_ELEMENT_IDS, paper_ids=list(seeds.paper_ids))
        seed_ids += [record["id"] async for record in result]
    return seed_ids


def _build_subgraph(rows, entity_types: list[str] | None, all_seed_ids: list[str]) -> Subgraph:
    """Builds the full subgraph from traversal rows — entity_types still
    applies (a cheap node-type filter, unrelated to node-count capping) but
    the 200-node cap does NOT happen here anymore (see _cap_nodes) so a
    collection filter gets a chance to run on the complete set first."""
    seed_ids = set(all_seed_ids)
    nodes: dict[str, GraphNode] = {}
    edges: list[GraphEdge] = []

    for row in rows:
        a_id, b_id = row["a_id"], row["b_id"]
        if entity_types is not None:
            if a_id not in seed_ids and not set(row["a_labels"]) & set(entity_types):
                continue
            if b_id not in seed_ids and not set(row["b_labels"]) & set(entity_types):
                continue

        nodes.setdefault(a_id, GraphNode(a_id, row["a_labels"], _clean_props(row["a_props"])))
        nodes.setdefault(b_id, GraphNode(b_id, row["b_labels"], _clean_props(row["b_props"])))
        edges.append(GraphEdge(a_id, b_id, row["rel_type"], dict(row["rel_props"])))

    return Subgraph(nodes=list(nodes.values()), edges=edges, seed_ids=all_seed_ids)


def _cap_nodes(subgraph: Subgraph, max_nodes: int) -> Subgraph:
    """Trims to max_nodes — same greedy "take highest-confidence edges
    first, an edge later in the list can still be admitted if it only
    touches already-admitted nodes" logic the old single-pass _cap_subgraph
    always used, just running over an already-collection-filtered edge list
    (still in its original confidence-sorted order) instead of raw rows."""
    if len(subgraph.nodes) <= max_nodes:
        return subgraph

    node_by_id = {n.node_id: n for n in subgraph.nodes}
    kept: dict[str, GraphNode] = {}
    edges: list[GraphEdge] = []
    for e in subgraph.edges:
        new_ids = {nid for nid in (e.source_id, e.target_id) if nid not in kept}
        if new_ids and len(kept) + len(new_ids) > max_nodes:
            continue  # would exceed the cap and doesn't already fit
        for nid in (e.source_id, e.target_id):
            kept.setdefault(nid, node_by_id[nid])
        edges.append(e)

    return Subgraph(nodes=list(kept.values()), edges=edges, seed_ids=subgraph.seed_ids)


def _clean_props(props: dict) -> dict:
    """Strips the embedding vector — dead weight in a subgraph result, never
    something a caller wants to see, unlike everything else on the node."""
    return {k: v for k, v in props.items() if k != "embedding"}
