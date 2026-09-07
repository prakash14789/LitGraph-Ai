"""Unit tests for graph_retriever._filter_by_collection and
_scope_chunks_to_anchor — pure computation over hand-built
Subgraph/GraphNode/GraphEdge/SeedResult, no Neo4j needed (same rationale as
test_context_builder.py/test_hybrid_scorer.py). The real Cypher traversal
these filter is covered separately by tests/integration/test_graph_retriever.py."""

from src.services.retrieval.graph_retriever import (
    GraphEdge,
    GraphNode,
    Subgraph,
    _filter_by_collection,
    _scope_chunks_to_anchor,
)
from src.services.retrieval.vector_retriever import ChunkSeed, SeedResult


def _paper(node_id: str, collection_id: str | None) -> GraphNode:
    return GraphNode(node_id=node_id, labels=["Paper"], properties={"collection_id": collection_id})


def _method(node_id: str, name: str) -> GraphNode:
    return GraphNode(node_id=node_id, labels=["Method"], properties={"canonical_name": name})


def test_drops_out_of_collection_paper_and_its_private_entity():
    # P1 (collection A) -> shared Method M, P1 -> private Method X
    # P2 (collection B) -> shared Method M, P2 -> private Method Y
    subgraph = Subgraph(
        nodes=[
            _paper("p1", "A"),
            _paper("p2", "B"),
            _method("m", "shared"),
            _method("x", "private-to-p1"),
            _method("y", "private-to-p2"),
        ],
        edges=[
            GraphEdge("p1", "m", "USES_METHOD", {}),
            GraphEdge("p2", "m", "USES_METHOD", {}),
            GraphEdge("p1", "x", "USES_METHOD", {}),
            GraphEdge("p2", "y", "USES_METHOD", {}),
        ],
        seed_ids=["m"],
    )

    filtered = _filter_by_collection(subgraph, "A")

    kept_ids = {n.node_id for n in filtered.nodes}
    assert kept_ids == {
        "p1",
        "m",
        "x",
    }  # p2 dropped, its private entity y orphaned+dropped, m survives (still connected to p1)
    assert all(e.source_id != "p2" and e.target_id != "p2" for e in filtered.edges)


def test_untagged_paper_dropped_too_not_treated_as_wildcard():
    # A paper with no collection_id at all (legacy/ungrouped) shouldn't leak
    # into a specific-collection view — "scoped to A" means only A.
    subgraph = Subgraph(
        nodes=[_paper("p1", "A"), _paper("p2", None), _method("m", "shared")],
        edges=[GraphEdge("p1", "m", "USES_METHOD", {}), GraphEdge("p2", "m", "USES_METHOD", {})],
        seed_ids=["m"],
    )

    filtered = _filter_by_collection(subgraph, "A")

    assert {n.node_id for n in filtered.nodes} == {"p1", "m"}


def test_no_filtering_needed_returns_subgraph_unchanged():
    subgraph = Subgraph(
        nodes=[_paper("p1", "A"), _method("m", "shared")],
        edges=[GraphEdge("p1", "m", "USES_METHOD", {})],
        seed_ids=["p1"],
    )

    filtered = _filter_by_collection(subgraph, "A")

    assert filtered is subgraph  # early-returned, not just equal


def test_empty_subgraph_stays_empty():
    subgraph = Subgraph(nodes=[], edges=[], seed_ids=[])

    filtered = _filter_by_collection(subgraph, "A")

    assert filtered.nodes == []
    assert filtered.edges == []


# --- _scope_chunks_to_anchor (audit finding: exhaustive-path chunk noise) --


def _chunk(paper_id: str) -> ChunkSeed:
    return ChunkSeed(
        paper_id=paper_id, text=f"chunk from {paper_id}", section_name="intro", score=0.9
    )


def test_scopes_to_the_single_anchor_paper():
    # "What methods does DeBERTa use?" shape — anchor IS the Paper.
    subgraph = Subgraph(
        nodes=[_paper("deberta", "?"), _method("m", "Adam")],
        edges=[GraphEdge("deberta", "m", "USES_METHOD", {})],
        seed_ids=["deberta"],
    )
    subgraph.nodes[0].properties["paper_id"] = "deberta-pid"
    seeds = SeedResult(
        entities=[],
        chunks=[_chunk("deberta-pid"), _chunk("unrelated-pid")],
        paper_ids=["deberta-pid", "unrelated-pid"],
    )

    scoped = _scope_chunks_to_anchor(seeds, subgraph)

    assert [c.paper_id for c in scoped.chunks] == ["deberta-pid"]


def test_keeps_every_paper_for_a_method_anchored_cross_paper_question():
    # "Which papers use BERT?" shape — the anchor is the Method node
    # itself, not a Paper, so ALL papers connected to it in the subgraph
    # are legitimate, not just one. Scoping to "the anchor's own paper_id"
    # would be wrong here (the anchor has none) and scoping to only the
    # first connected paper would wrongly narrow a genuinely cross-paper
    # question — this is the exact risk flagged when this fix was audited.
    subgraph = Subgraph(
        nodes=[
            _method("bert", "BERT"),
            _paper("a", "?"),
            _paper("b", "?"),
            _paper("c", "?"),
        ],
        edges=[],
        seed_ids=["bert"],
    )
    for node, pid in zip(subgraph.nodes[1:], ["paper-A", "paper-B", "paper-C"], strict=True):
        node.properties["paper_id"] = pid
    seeds = SeedResult(
        entities=[],
        chunks=[_chunk("paper-A"), _chunk("paper-B"), _chunk("paper-C"), _chunk("paper-UNRELATED")],
        paper_ids=["paper-A", "paper-B", "paper-C", "paper-UNRELATED"],
    )

    scoped = _scope_chunks_to_anchor(seeds, subgraph)

    assert sorted(c.paper_id for c in scoped.chunks) == ["paper-A", "paper-B", "paper-C"]


def test_falls_back_to_original_chunks_when_no_paper_node_present():
    subgraph = Subgraph(nodes=[_method("m", "BERT")], edges=[], seed_ids=["m"])
    seeds = SeedResult(entities=[], chunks=[_chunk("x")], paper_ids=["x"])

    scoped = _scope_chunks_to_anchor(seeds, subgraph)

    assert scoped is seeds


def test_falls_back_to_original_chunks_when_scoping_would_leave_none():
    subgraph = Subgraph(nodes=[_paper("p", "?")], edges=[], seed_ids=["p"])
    subgraph.nodes[0].properties["paper_id"] = "p-pid"
    seeds = SeedResult(
        entities=[], chunks=[_chunk("some-other-paper")], paper_ids=["some-other-paper"]
    )

    scoped = _scope_chunks_to_anchor(seeds, subgraph)

    assert scoped is seeds
