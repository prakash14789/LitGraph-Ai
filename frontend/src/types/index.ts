// Mirrors src/api/schemas/query.py and src/models/paper.py — kept minimal
// to what api.ts actually needs today (FE-001's own scope is the API
// client shell, not full page implementations); extend per-field as
// FE-002/003/GRAPH pages start consuming more of each response.

export interface Citation {
  paper_id: string;
  title: string | null;
  year: number | null;
}

export interface SubgraphNode {
  id: string;
  labels: string[];
  properties: Record<string, unknown>;
  score: number;
  vector_similarity: number;
  graph_distance: number | null;
  avg_edge_confidence: number;
}

export interface SubgraphEdge {
  source: string;
  target: string;
  rel_type: string;
  properties: Record<string, unknown>;
}

export interface RetrievedSubgraph {
  nodes: SubgraphNode[];
  edges: SubgraphEdge[];
}

export interface RetrievalStats {
  entity_seeds: number;
  chunk_seeds: number;
  graph_nodes: number;
  ranked_nodes: number;
  context_tokens: number;
  context_truncated: boolean;
  latency_ms: number;
}

export interface QueryResponse {
  answer: string;
  citations: Citation[];
  retrieved_subgraph: RetrievedSubgraph;
  retrieval_stats: RetrievalStats;
  warning: string | null; // POLISH-006 — set when the faithfulness self-audit scores low
}

export interface SourceChunk {
  paper_id: string;
  paper_title: string | null;
  section_name: string;
  page_number: number | null;
  score: number;
  text: string;
}

export interface VanillaQueryResponse {
  answer: string;
  sources: SourceChunk[];
  latency_ms: number;
  context_tokens: number; // COMPARE-001 — matches QueryResponse's retrieval_stats.context_tokens
}

export interface CompareQueryResponse {
  graphrag: QueryResponse;
  vanilla: VanillaQueryResponse;
  total_latency_ms: number;
  query_log_id: string; // COMPARE-002 — vote target for POST /query/compare/{id}/vote
}

// Mirrors src/models/query_log.py's CompareVerdict (COMPARE-002).
export type CompareVerdict = "vanilla" | "graphrag" | "tie_good" | "tie_bad";

// Mirrors src/api/schemas/query.py's CompareHistoryItem — a past
// /query/compare call, full fidelity (not just answer text) since
// query_log now stores the complete response payloads.
export interface CompareHistoryItem {
  query_log_id: string;
  query_text: string;
  created_at: string;
  compare_verdict: CompareVerdict | null;
  total_latency_ms: number;
  graphrag: QueryResponse | null;
  vanilla: VanillaQueryResponse | null;
}

// Mirrors src/api/schemas/chat.py's ChatResponse — the server-side mirror
// of chatStore.ts's own Chat (that TS interface stays the UI's real shape;
// this is what the backend actually stores/returns for it).
export interface ChatRecord {
  id: string;
  collection_id: string | null;
  title: string;
  messages: Record<string, unknown>[];
  created_at: string;
  updated_at: string;
}

export type IngestionStatus = "pending" | "processing" | "completed" | "failed";

// Mirrors src/models/extraction_job.py's JobStatus values.
export type JobStage =
  | "queued"
  | "parsing"
  | "chunking"
  | "embedding"
  | "extracting_entities"
  | "extracting_relations"
  | "resolving_entities"
  | "writing_graph"
  | "completed"
  | "failed";

// Mirrors src/api/schemas/papers.py's PaperListItem exactly.
export interface Paper {
  id: string;
  title: string;
  authors: string[];
  year: number | null;
  venue: string | null;
  ingestion_status: IngestionStatus;
  collection_id: string | null;
  created_at: string;
  job_status: JobStage | null;
  job_error: string | null;
  job_started_at: string | null;
}

// Mirrors src/api/schemas/collections.py's CollectionResponse (POLISH-005 —
// organizational only, does NOT scope Chat/Graph retrieval; see api.ts).
export interface Collection {
  id: string;
  name: string;
  description: string | null;
  created_at: string;
  paper_count: number;
}

// Mirrors src/api/schemas/papers.py's PaperEntity/PaperRelationship/PaperDetail (FE-002).
export interface PaperEntity {
  id: string;
  type: string;
  name: string;
}

export interface PaperRelationship {
  type: string;
  source: string;
  target: string;
  properties: Record<string, unknown>;
}

export interface PaperDetail extends Paper {
  abstract: string | null;
  doi: string | null;
  arxiv_id: string | null;
  sections: Record<string, unknown> | null;
  entities: PaperEntity[];
  relationships: PaperRelationship[];
}

// Mirrors src/api/schemas/graph.py (GRAPH-001).
export interface GraphOverview {
  total_nodes: number;
  total_edges: number;
  node_counts: Record<string, number>;
  edge_counts: Record<string, number>;
}

export interface GraphNode {
  id: string;
  labels: string[];
  properties: Record<string, unknown>;
  usage_count: number | null;
}

export interface GraphSubgraphResponse {
  nodes: GraphNode[];
  edges: SubgraphEdge[]; // same source/target/rel_type/properties shape, reused as-is
}

export interface SearchResultItem {
  id: string;
  labels: string[];
  properties: Record<string, unknown>;
  name: string | null;
  score: number;
}

export interface SearchResponse {
  results: SearchResultItem[];
}

export interface RelatedEntity {
  rel_type: string;
  direction: "outgoing" | "incoming";
  id: string;
  labels: string[];
  name: string | null;
  properties: Record<string, unknown>;
}

export interface EntityDetailResponse {
  id: string;
  labels: string[];
  properties: Record<string, unknown>;
  usage_count: number | null;
  relationships: RelatedEntity[];
}
