import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { GitCompare, Network, Send, Trash2 } from "lucide-react";
import { useState } from "react";
import ReactMarkdown from "react-markdown";

import { GraphCanvas } from "@/components/GraphCanvas";
import { Button } from "@/components/ui/button";
import { apiErrorMessage, cn } from "@/lib/utils";
import { litgraphApi } from "@/services/api";
import type { CompareHistoryItem, CompareQueryResponse, CompareVerdict } from "@/types";

const HISTORY_QUERY_KEY = ["compareHistory"];

const VERDICT_OPTIONS: { verdict: CompareVerdict; label: string }[] = [
  { verdict: "vanilla", label: "Vanilla was better" },
  { verdict: "graphrag", label: "GraphRAG was better" },
  { verdict: "tie_good", label: "Both equally good" },
  { verdict: "tie_bad", label: "Both bad" },
];

// COMPARE-001. Single-shot comparison, not a chat history — one query in,
// both systems' answers out, side by side. Reuses litgraphApi.compareQuery
// (RETRIEVAL-006's POST /query/compare), which already runs both pipelines
// concurrently server-side, so this page's own job is display only.
export function ComparePage() {
  const queryClient = useQueryClient();
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<CompareQueryResponse | null>(null);
  const [mobileTab, setMobileTab] = useState<"vanilla" | "graphrag">("graphrag");
  const [verdict, setVerdict] = useState<CompareVerdict | null>(null);
  // Live finding 2026-08-25: this page never had a collection scope at all
  // (POLISH-005b left it global on purpose, but the backend has accepted
  // collection_id on /query/compare since RETRIEVAL-006) - both systems
  // silently searched the full corpus regardless of any folder the user
  // meant to compare within. Same plain <select> pattern GraphPage already
  // uses, not a new component.
  const [collectionId, setCollectionId] = useState<string | null>(null);
  const collectionsQuery = useQuery({
    queryKey: ["collections"],
    queryFn: () => litgraphApi.getCollections().then((r) => r.data),
  });

  // History — server-side (query_log, via the new /query/compare/history
  // endpoints), not localStorage: Compare never had a client-side history
  // concept before this, so there's no existing local data to reconcile.
  const historyQuery = useQuery({
    queryKey: HISTORY_QUERY_KEY,
    queryFn: () => litgraphApi.getCompareHistory().then((r) => r.data),
  });
  const deleteHistoryMutation = useMutation({
    mutationFn: (id: string) => litgraphApi.deleteCompareHistory(id),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: HISTORY_QUERY_KEY }),
  });

  const submit = async () => {
    const q = query.trim();
    if (!q || loading) return;
    setLoading(true);
    setError(null);
    setVerdict(null);
    try {
      const { data } = await litgraphApi.compareQuery(q, collectionId);
      setResult(data);
      void queryClient.invalidateQueries({ queryKey: HISTORY_QUERY_KEY });
    } catch (err) {
      // Live finding 2026-08-21: result used to stay untouched on a failed
      // retry, so a previous query's full answer+sources kept rendering
      // right under the (small, easy-to-miss) error line - reading exactly
      // like "this query got sources but no answer" when it was really a
      // stale, unrelated answer from an earlier query.
      setResult(null);
      setError(apiErrorMessage(err, "Comparison failed. Please try again."));
    } finally {
      setLoading(false);
    }
  };

  // Older query_log rows (before this feature added the full-response JSONB
  // columns) only have answer text, not the citations/subgraph/sources
  // detail a CompareQueryResponse needs — reopening those shows a message
  // instead of a broken/empty comparison.
  const openHistoryItem = (item: CompareHistoryItem) => {
    if (!item.graphrag || !item.vanilla) {
      setResult(null);
      setError("This older history entry predates full-detail history — only its question is on record.");
      return;
    }
    setError(null);
    setVerdict(item.compare_verdict);
    setResult({
      graphrag: item.graphrag,
      vanilla: item.vanilla,
      total_latency_ms: item.total_latency_ms,
      query_log_id: item.query_log_id,
    });
  };

  // COMPARE-002 — optional, changeable within session: each click just
  // re-POSTs and overwrites the previous verdict server-side.
  const vote = async (v: CompareVerdict) => {
    if (!result) return;
    setVerdict(v);
    try {
      await litgraphApi.voteCompare(result.query_log_id, v);
    } catch {
      // ponytail: a failed vote isn't worth its own error UI — it's an
      // optional, low-stakes self-improvement signal, not core functionality.
    }
  };

  return (
    <div className="flex h-full">
      <CompareHistorySidebar
        items={historyQuery.data ?? []}
        activeQueryLogId={result?.query_log_id ?? null}
        onSelect={openHistoryItem}
        onDelete={(id) => deleteHistoryMutation.mutate(id)}
      />
      <div className="flex h-full min-w-0 flex-1 flex-col">
        <div className="border-b border-border bg-card/40 p-4">
          <div className="mx-auto mb-2 flex max-w-3xl justify-end">
            <select
              value={collectionId ?? ""}
              onChange={(e) => setCollectionId(e.target.value || null)}
              className="rounded-md border border-input bg-background px-2 py-1 text-xs"
              aria-label="Scope comparison to a collection"
              title="Runs both GraphRAG and vanilla RAG against only this collection's papers instead of the full corpus."
            >
              <option value="">All papers</option>
              {(collectionsQuery.data ?? []).map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>
          </div>
          <div className="mx-auto flex max-w-3xl items-end gap-2 rounded-xl border border-border bg-card p-1.5 shadow-sm transition-shadow focus-within:shadow-md focus-within:ring-1 focus-within:ring-ring">
            <textarea
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  void submit();
                }
              }}
              rows={1}
              placeholder="Ask a question to compare GraphRAG vs. vanilla RAG..."
              className="max-h-40 flex-1 resize-none bg-transparent px-2.5 py-1.5 text-sm focus-visible:outline-none"
            />
            <Button size="icon" onClick={() => void submit()} disabled={!query.trim() || loading} aria-label="Compare">
              <Send className="h-4 w-4" />
            </Button>
          </div>
          {error && <p className="mx-auto mt-2 max-w-3xl text-sm text-destructive">{error}</p>}
        </div>

        {/* Mobile tab switcher — desktop shows both panels side by side always. */}
        <div className="flex border-b border-border lg:hidden">
          {(["graphrag", "vanilla"] as const).map((tab) => (
            <button
              key={tab}
              onClick={() => setMobileTab(tab)}
              className={cn(
                "flex-1 px-4 py-2 text-sm font-medium",
                mobileTab === tab
                  ? "border-b-2 border-primary text-primary"
                  : "text-muted-foreground"
              )}
            >
              {tab === "graphrag" ? "GraphRAG" : "Vanilla RAG"}
            </button>
          ))}
        </div>

        <div className="flex-1 overflow-y-auto lg:overflow-hidden">
          {!result && !loading && (
            <div className="flex h-full items-center justify-center text-center text-muted-foreground">
              Ask a question to compare both systems side by side.
            </div>
          )}

          <div className="grid h-full min-h-0 lg:grid-cols-2 lg:divide-x lg:divide-border">
            {/* min-h-0: a grid item's default min-height is `auto`, which
                means it won't shrink below its content's natural height -
                so Panel's own h-full+overflow-y-auto never actually
                engaged, the box just grew past the outer lg:overflow-hidden
                instead of scrolling internally. Live finding 2026-08-22:
                this cut off GraphRAG's answer with no visible scrollbar,
                and made Vanilla RAG's answer (genuinely present, see
                llm_client.py's empty-content fix) look "missing" - it was
                just sitting below the unreachable fold under its sources. */}
            <div className={cn("min-h-0 lg:block", mobileTab === "graphrag" ? "block" : "hidden")}>
              <Panel
                title="GraphRAG"
                icon={Network}
                accentClass="border-t-primary"
                loading={loading}
                answer={result?.graphrag.answer}
              >
                {result && (
                  <>
                    {/* POLISH-006 — same warning banner as ChatPage's MessageBubble */}
                    {result.graphrag.warning && (
                      <div className="mb-3 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-400">
                        {result.graphrag.warning}
                      </div>
                    )}
                    <StatsRow
                      latencyMs={result.graphrag.retrieval_stats.latency_ms}
                      tokens={result.graphrag.retrieval_stats.context_tokens}
                      sourceCount={result.graphrag.citations.length}
                    />
                    {result.graphrag.retrieved_subgraph.nodes.length > 0 && (
                      <div className="mb-3 h-80 overflow-hidden rounded-lg border border-border">
                        <GraphCanvas
                          nodes={result.graphrag.retrieved_subgraph.nodes}
                          edges={result.graphrag.retrieved_subgraph.edges}
                          compact
                        />
                      </div>
                    )}
                  </>
                )}
              </Panel>
            </div>

            <div className={cn("min-h-0 lg:block", mobileTab === "vanilla" ? "block" : "hidden")}>
              <Panel
                title="Vanilla RAG"
                icon={GitCompare}
                accentClass="border-t-muted-foreground"
                loading={loading}
                answer={result?.vanilla.answer}
              >
                {result && (
                  <>
                    <StatsRow
                      latencyMs={result.vanilla.latency_ms}
                      tokens={result.vanilla.context_tokens}
                      sourceCount={result.vanilla.sources.length}
                    />
                    {result.vanilla.sources.length > 0 && (
                      <div className="mb-3 space-y-1.5">
                        {result.vanilla.sources.map((s, i) => (
                          <div key={i} className="rounded-lg border border-border bg-card p-2 text-xs shadow-sm">
                            <p className="truncate font-medium">{s.paper_title ?? "Untitled paper"}</p>
                            <p className="truncate text-muted-foreground">
                              {s.section_name} · score {s.score.toFixed(2)}
                            </p>
                          </div>
                        ))}
                      </div>
                    )}
                  </>
                )}
              </Panel>
            </div>
          </div>

          {result && !loading && (
            <div className="flex flex-wrap items-center justify-center gap-2 border-t border-border p-4">
              <span className="mr-1 text-sm text-muted-foreground">Which answer was better?</span>
              {VERDICT_OPTIONS.map((opt) => (
                <Button
                  key={opt.verdict}
                  size="sm"
                  variant={verdict === opt.verdict ? "default" : "outline"}
                  onClick={() => void vote(opt.verdict)}
                >
                  {opt.label}
                </Button>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

function CompareHistorySidebar({
  items,
  activeQueryLogId,
  onSelect,
  onDelete,
}: {
  items: CompareHistoryItem[];
  activeQueryLogId: string | null;
  onSelect: (item: CompareHistoryItem) => void;
  onDelete: (id: string) => void;
}) {
  return (
    <aside className="hidden h-full w-64 shrink-0 flex-col overflow-y-auto border-r border-border bg-gradient-to-b from-card/60 to-card/20 lg:flex">
      <div className="px-3 pb-1.5 pt-4">
        <span className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
          Compare history
        </span>
      </div>
      <div className="flex-1 space-y-0.5 px-2 pb-3">
        {items.map((item) => (
          <div
            key={item.query_log_id}
            className={cn(
              "group flex w-full items-center gap-1 rounded-md border-l-2 pl-2.5 pr-1 text-left text-sm transition-colors",
              item.query_log_id === activeQueryLogId
                ? "border-l-2 border-primary bg-primary/10 font-medium text-foreground"
                : "border-transparent text-foreground/80 hover:bg-accent"
            )}
          >
            <button
              onClick={() => onSelect(item)}
              className="min-w-0 flex-1 truncate py-1.5 text-left"
              title={item.query_text}
            >
              {item.query_text}
            </button>
            <button
              onClick={() => {
                if (window.confirm("Delete this comparison from history?")) onDelete(item.query_log_id);
              }}
              aria-label={`Delete "${item.query_text}"`}
              className="shrink-0 rounded p-1 opacity-0 transition-opacity hover:bg-destructive/10 hover:text-destructive group-hover:opacity-100"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          </div>
        ))}
        {items.length === 0 && (
          <p className="px-2 py-3 text-xs text-muted-foreground">
            No comparisons yet — ask something to start your history.
          </p>
        )}
      </div>
    </aside>
  );
}

function Panel({
  title,
  icon: Icon,
  accentClass,
  loading,
  answer,
  children,
}: {
  title: string;
  icon: typeof Network;
  accentClass: string;
  loading: boolean;
  answer: string | undefined;
  children?: React.ReactNode;
}) {
  return (
    <div className={cn("h-full overflow-y-auto border-t-4 bg-card/40 p-4", accentClass)}>
      <h2 className="mb-3 flex items-center gap-1.5 text-sm font-semibold uppercase tracking-wide text-muted-foreground">
        <Icon className="h-4 w-4" />
        {title}
      </h2>

      {loading && (
        <div className="flex items-center gap-1 rounded-xl border border-border bg-card px-4 py-3 shadow-sm">
          <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-muted-foreground [animation-delay:-0.3s]" />
          <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-muted-foreground [animation-delay:-0.15s]" />
          <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-muted-foreground" />
        </div>
      )}

      {/* children (stats/sources) no longer gated behind `answer` - live
          finding 2026-08-20: an empty-string answer (a real backend edge
          case, now fixed at the source in llm_client.py, but worth staying
          defensive against here too) used to hide the retrieved
          sources/citations along with it, even though retrieval had
          genuinely succeeded and that context is still useful on its own. */}
      {!loading && children}
      {!loading &&
        (answer ? (
          <div className="markdown rounded-xl border border-border bg-card px-4 py-3 text-sm shadow-sm">
            <ReactMarkdown>{answer}</ReactMarkdown>
          </div>
        ) : (
          answer !== undefined && (
            <p className="rounded-xl border border-dashed border-border px-4 py-3 text-sm text-muted-foreground">
              No answer was generated for this query.
            </p>
          )
        ))}
    </div>
  );
}

function StatsRow({
  latencyMs,
  tokens,
  sourceCount,
}: {
  latencyMs: number;
  tokens: number;
  sourceCount: number;
}) {
  return (
    <div className="mb-3 flex gap-3 text-xs text-muted-foreground">
      <span>{latencyMs}ms</span>
      <span>{tokens} tokens</span>
      <span>{sourceCount} sources</span>
    </div>
  );
}
