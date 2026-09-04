# Problems Faced

A running log of real problems hit while building LitGraph, their root cause,
and how each was fixed. Read this before re-debugging something that looks
familiar — a lot of these are easy to rediscover the hard way twice.

**How to use this file:** whenever a real bug, crash, or bad behavior is
diagnosed and fixed, add an entry under the relevant section (or a new
section if it doesn't fit) using this template:

```
### <short problem name>
- **Problem:** what broke, observed how.
- **Root cause:** the actual mechanism, not the symptom.
- **Fix:** what changed, file(s) touched.
```

Newest problems go at the top of their section. Don't bother logging pure
feature work — only things that were actually *wrong* and had to be traced
and corrected.

---

## 2026-08-25 session — GraphRAG comparison queries + LLM failover

### P0.2 follow-up: AFTER's balanced retrieval still scored 6/8 — root cause pinned down, not just pattern-matched
- **Problem:** after fixing vanilla RAG's per-paper starvation (see "Flat
  top-K budget, third occurrence" below), fact-recall on the same checklist
  went 7.5-8/8 (BEFORE, skewed) → 6/8 (AFTER, verified-even 6/6/6 split) —
  worse, despite AFTER's context being a confirmed *strict superset* of
  BEFORE's (10/10 BEFORE chunks present in AFTER's 18, byte-for-byte; 8 new
  ALBERT chunks added, none removed). Initially tempting to wave this off as
  "P1.2 already proved generation variance is a thing" — explicitly rejected
  as an unearned pattern-match, since P1.2 proved that on the *graph
  scorer's* context, not this one.
- **Root cause, verified by elimination, not assumed:** (1) ran AFTER's
  retrieval 3x headless — byte-identical hash all 3 times, so retrieval
  itself is deterministic here too. (2) Directly diffed the pre-MMR pool
  against the post-MMR result: 0 chunks removed — the multi-paper path's
  candidate count (18) never exceeds `top_k` (18), so `_mmr_select()`'s
  early-return skips the whole dedup pass. Dedup-ate-a-fact theory ruled
  out. (3) Checked round-robin ordering: ALBERT's highest-value chunk (the
  one carrying the 70%-of-params *and* 1.7x-throughput numbers together)
  sits at index 2 of 18 — an early, favorable position, not buried in the
  "lost in the middle" zone. Position-bias theory ruled out. (4) With both
  named theories eliminated, generated the answer 3x against this exact
  frozen 18-chunk context and inspected the logs: run 1's prompt (13,293
  tokens — up from BEFORE's 6,980, a direct consequence of the fix now
  returning 18 chunks instead of 10) tripped Gemini's `413 payload_too_large`
  and cascaded all the way to OpenRouter's free `nemotron` fallback model.
  **The fix's own success — retrieving more, genuinely relevant chunks —
  pushed the prompt over a payload threshold the smaller BEFORE prompt never
  hit, silently downgrading which model answers the question.** Layered on
  top: the 3 same-context generations didn't even agree with each other
  (checkpoint-name-specific facts, exact 70%-vs-235M/334M phrasing, and the
  "undertrained" framing word all varied run to run) — real sampling
  variance, this time *earned* by an actual 3x-frozen-context test, not
  inherited from P1.2 by analogy.
- **Fix: not yet applied — root cause newly pinned down this pass, not
  patched.** Two independent problems, deliberately **not** bundled into one
  vague "generation layer flakiness" line — different owners, different
  fixes, different urgency:

  **Ticket A — provider-cascade correctness cliff (urgent).** A silent
  413→nemotron fallback means a materially weaker model can answer without
  anything telling the user (or a future eval run) that it happened — a 6/8
  answer from nemotron looks identical to an 8/8 from Gemini until someone
  checks server logs. Confirmed by reading the code, not assumed: `complete()`
  (`llm_client.py`) returns a bare `str` — the provider/model that actually
  answered exists only in `structlog` calls (`llm.provider_failover`,
  `llm.key_rotated`), never returned to the caller. `GeneratedAnswer`
  (vanilla_rag/generator.py) carries only `text`/`context_tokens`;
  `VanillaQueryResponse`/`QueryResponse` (api/schemas/query.py) have no
  field for it at all — `QueryResponse.warning` is the closest existing
  precedent for surfacing an in-band caveat to the caller. Also checked
  whether 13.3K tokens was an edge case or now-typical: it's typical, not
  rare. `retrieve()`'s post-P0.1 `effective_top_k` formula
  (`chunks_per_paper * len(paper_ids)`, capped at 3x) returns 12 chunks at 2
  papers, 18 at 3 (the case that tripped it), 24 at 4, capping at 30 chunks
  for 5+ papers — at ~680 measured tokens/chunk that's ~9.5K/~13.6K/~17.7K/
  ~21.8K tokens respectively, so **every 3+-paper comparison is now at real
  risk**, not just this specific query. Checked whether GraphRAG has the
  same exposure: it doesn't — `context_builder.py` already enforces a real,
  ticket-literal `_MAX_CONTEXT_TOKENS = 8000` hard cap with actual trimming
  logic, independent of `context_nodes_per_paper`'s node-count scaling (that
  setting decides which nodes *compete* for the already-capped budget, not
  how big the budget is). The gap is specifically `vanilla_rag/generator.py`
  — it concatenates every retrieved chunk's full text with **zero token
  ceiling**; before P0.1, the flat `top_k=10` accidentally capped it near
  ~7K tokens as a side effect, and P0.1 removed that accidental ceiling
  without replacing its budget-limiting role. Next step for whoever owns
  this: a real token budget in `vanilla_rag/generator.py` (same shape as
  `context_builder.py`'s existing one), plus threading provider/model info
  from `complete()` up through `GeneratedAnswer` into the response so a 413
  fallback is visible in-band, not just in logs.

  **Ticket B — generation sampling variance (known, bounded, lower
  priority).** Confirmed via the 3x-identical-context test above: exact
  fact phrasing (checkpoint names, %-vs-raw-parameter framing, the
  "undertrained" wording) varied run to run on frozen input. Same remaining
  lever P1.2 already named — temperature reduction or self-consistency
  voting — quantifiable and can be consciously accepted rather than chased
  immediately, unlike Ticket A which is a silent correctness gap.

### Flat top-K budget, third occurrence — vanilla RAG's own retriever
- **Problem:** same 8-item RoBERTa/ELECTRA/ALBERT checklist against scoped
  vanilla RAG starved ALBERT to 1/10 chunks — the same "one shared budget,
  N papers" shape already fixed twice in GraphRAG (graph scorer's top-K cut,
  seed selection), now confirmed a third time in a structurally different
  retriever with no graph-proximity signal to fall back on.
- **Root cause:** `vanilla_rag/retriever.py`'s `retrieve()` ran one global
  top-K similarity query with no per-paper accounting at all. First attempt
  (naive top-K widen, 10→18) was headless-verified to **not actually fix
  it** — ALBERT moved from 1/10 (10%) to only 2/18 (11%), because unlike
  GraphRAG's graph-distance term (which gives every 1-hop node equal footing
  regardless of raw text similarity), vanilla RAG has zero structural signal
  besides text similarity — a paper whose chunks are just less similar to
  the query's exact wording stays crowded out at any pool size,
  proportionally. Caught before reporting it as fixed; redesigned properly
  instead of rounding "didn't get to it" up to "fixed."
- **Fix:** genuine per-paper quota — `_fetch_per_paper()` runs one Qdrant
  query *per paper* (ranked only against that paper's own chunks), then
  round-robin merges by within-paper rank, plus an MMR-style dedup pass
  (`_mmr_select()`, cosine ≥0.93) to stop chunking's overlap window letting
  two near-identical adjacent chunks both occupy a slot. `config.py`'s new
  `chunks_per_paper` setting drives the budget scaling, same shape as
  GraphRAG's `context_nodes_per_paper`. Verified headlessly: even 6/6/6
  split, byte-identical across repeated runs (see P0.2 entry above for what
  this did — and didn't — fix downstream).

### Compare page never sent `collection_id` at all
- **Problem:** folder-scoping investigation (suspected leakage — "Untitled
  paper"/DistilBERT showing up, ALBERT missing) traced back further than any
  retrieval bug: the Compare page had no collection selector UI at all, and
  `compareQuery()` in `api.ts` didn't even accept a `collection_id`
  parameter — both GraphRAG and vanilla RAG ran fully unscoped on every
  Compare-page query, regardless of which folder the user thought they'd
  selected.
- **Root cause:** `ComparePage.tsx` was built before POLISH-005b's
  collection-scoping work landed on the other pages (Chat, Graph) and never
  got the same selector wired in.
- **Fix:** `ComparePage.tsx` — added a collection `<select>` (same pattern
  as `GraphPage.tsx`'s), `useState`-tracked `collectionId` passed into
  `submit()`. `api.ts`'s `compareQuery(query, collectionId?)` now sends
  `collection_id` on the request. Verified zero cross-collection leakage by
  replaying the exact request shape the UI now sends.

### GraphRAG's own top-K cut let near-duplicate claims eat two slots
- **Problem:** worded variants of the same fact ("BERT advances the state
  of the art for eleven NLP tasks", differing only in trailing
  punctuation/whitespace from repeated extraction across sections) could
  both survive into the top-K context, at a genuinely distinct fact's
  expense.
- **Root cause:** `score_subgraph()`'s ranking cut had no awareness that two
  kept nodes could be near-identical text — extraction across a paper's
  sections re-derives the same headline claim more than once.
- **Fix:** `_dedupe_near_duplicates()` in `hybrid_scorer.py` — stdlib
  `difflib.SequenceMatcher` (not a second `embed()` pass; the actual
  observed duplicates were near-identical *text*, which a cheap
  string-similarity check catches directly and more cheaply), threshold
  0.90, greedy walk of the already best-first list, top-up backstop if
  dedup would otherwise underfill top_k. Verified: 0 near-duplicate pairs
  remain in the top-K cut; a suspected residual duplicate turned out to be a
  false alarm from print truncation, not a real repeat.

### GraphRAG's 5.5/8 outlier run — confirmed generation variance, not a retrieval bug
- **Problem:** after the fix above, one run of three still landed at 5.5/8
  instead of 8/8 or 6.83/8 average — needed to know whether that was
  retrieval instability (a real bug) or the LLM's own sampling noise (not a
  retrieval fix's job to solve) before spending more time on either.
- **Root cause, confirmed not assumed:** ran the headless retrieval pipeline
  3x back to back — context text came back **byte-for-byte identical**
  every time. Retrieval is deterministic here; whatever produces the score
  spread happens purely in what the LLM chooses to include when generating
  from identical input.
- **Fix:** none applied — correctly scoped as generation-layer, not
  retrieval-layer. Next lever if picked up: temperature reduction or
  self-consistency voting, not more retrieval work.

### Same bug, one stage earlier — seed selection silently dropped a named paper (now fixed)
- **Problem:** asking GraphRAG to compare BERT/GPT-2/XLNet answered
  BERT-vs-XLNet only and silently dropped GPT-2, even though GPT-2's
  `Paper` node exists in the graph.
- **Root cause:** `vector_retriever.py`'s seed selection
  (`vector_top_k=10`, `entity_top_k=5`) was the *same* "one shared budget, N
  named papers" shape as the two entries above, one pipeline stage earlier —
  a GPT-2 `Claim` ranked #7 in the raw entity-seed pool, just past the
  default `entity_top_k=5` cutoff (its chunk text separately doesn't even
  place in the top 40 raw chunk results for this query — a genuinely
  distinct-topic case, not the same confidence-tie-break shape as the graph
  scorer's bug).
- **Fix:** `_round_robin_by_key()` in `vector_retriever.py` — over-fetches a
  wider raw candidate pool (`top_k * 4`, capped at 60), then round-robins by
  best-guess source paper before truncating, discovering paper diversity
  from the pool itself rather than needing a known paper list upfront (the
  other two fixes' mechanism doesn't work here — this *is* the stage that
  computes the paper list). Applied to both entity-seed and chunk-seed
  search. Verified: GPT-2 now surfaces both headlessly and in a full
  end-to-end LLM call.

### GraphRAG lost secondary facts on multi-entity comparison queries
- **Problem:** "Compare RoBERTa, ELECTRA, and ALBERT's improvements on BERT"
  scored 6/8 on a fact checklist vs. vanilla RAG's 8/8, and inconsistently —
  a different half of the checklist missing each run.
- **Root cause:** `hybrid_scorer.py`'s `_vector_similarity()` only computed a
  real relevance score for nodes that were already top-K entity seeds or a
  chunk-matched Paper — every other node (the vast majority of a multi-paper
  subgraph) defaulted to `0.0`. Past the first graph hop, the ranking formula
  (`0.4·sim + 0.4·(1/hop) + 0.2·confidence`) collapses to a pure
  extraction-confidence tie-break with zero query relevance — confirmed live,
  a genuinely relevant ALBERT throughput-tradeoff claim (confidence 0.91)
  ranked #62 of 200, losing its top-20 slot to three irrelevant prior-work
  citations (confidence 1.0). Compounded by `context_max_nodes=20` being a
  flat constant regardless of how many papers a query touches — a 5-paper
  comparison and a 1-paper question shared the identical budget.
- **Fix:** `hybrid_scorer.py` — `_vector_similarities()` now embeds the query
  once and batch-embeds every subgraph node not already covered by a
  seed/chunk match (reuses the existing local embedder, +~0.9s, zero LLM
  calls). `score_subgraph()` also scales its top-K cut by
  `len(seeds.paper_ids)` via new `config.py` setting
  `context_nodes_per_paper` (floor at the old default, capped at 3x — driven
  by retrieval structure, not by parsing the question for "compare"/"vs").
  Threaded `query=` through both callers (`api/routes/query.py`,
  `services/agent/tools.py`). Verified: GraphRAG hit 8/8 in its best run
  (never happened before), average rose 6/8 → 6.83/8 across 3 runs. **Not
  fully solved** — one run still landed at 5.5/8 on generation-layer
  variance (retrieval stats were identical across all 3 runs, so the
  remaining flakiness is in what the LLM chooses to include, not retrieval).
  See the published report for full numbers:
  `tests/eval/eval_dataset.json`'s new `mec-01`/`mec-02`/`mec-03` cases.

### Groq 413 "payload too large" wasted 7 rotations before failing over
- **Problem:** a Compare-page query took 174s server-side — well past the
  client's old 120s timeout — even though the backend eventually answered
  fine.
- **Root cause:** `llm_client.py`'s `_KeyRing.advance()` treated a 413
  ("request too large") identically to a 429 quota error — rotating through
  every remaining key on the *same* provider before moving to the next
  provider. A 413 is a per-request payload-size rejection, not a per-key
  quota counter — it fails identically on every key of that provider, so
  rotating keys on it is 7 guaranteed-identical wasted round-trips (Groq
  413'd on all 7 configured keys in a row; confirmed via backend logs).
- **Fix:** `llm_client.py` — new `_KeyRing.skip_provider()` jumps straight
  to the next provider on a 413 instead of cycling the current provider's
  keys; `complete()`'s except block checks `status_code == 413` and calls it
  instead of `advance()`. Separately, `frontend/src/services/api.ts`'s axios
  client timeout raised 120s → 240s to match the real observed worst-case
  latency of a full Groq→Gemini→OpenRouter failover chain under quota
  contention (was already bumped once before, 60s → 120s, on the same
  underlying issue — see the "Fix LLM answer truncation..." entry below).

### uvicorn `--reload` repeatedly failed to detect real file changes
- **Problem:** several times during this session's edits (`retriever.py`,
  `vector_retriever.py`, `hybrid_scorer.py`), a headless-verified-correct
  fix kept producing the old (broken) behavior against the running server —
  confirmed by watching a specific stale chunk distribution persist after
  the fix.
- **Root cause:** the WatchFiles reloader silently missed the file-change
  event — no error, no reload log line, just kept serving the pre-edit
  process.
- **Fix:** no code fix — workaround only. Hard-stop the uvicorn process and
  relaunch fresh (`python -m uvicorn ... --reload`) after any edit that
  isn't showing up, then wait on `/health` before re-testing. Treat a fix
  that "didn't work" as possibly-stale-server before assuming the code is
  wrong.

### Two pre-existing stale test assertions, unrelated to this session, fixed opportunistically
- **Problem:** final full-suite regression run surfaced 2 failures in
  `tests/unit/test_llm_client.py` unrelated to anything touched this
  session.
- **Root cause:** `_FALLBACK_MODEL["groq"]` had already changed from
  `"llama-3.3-70b-versatile"` to `"openai/gpt-oss-120b"` in a prior,
  already-committed session (per the code's own dated comment — the old
  model was decommissioned 2026-08-19) — two assertions in the test file
  were never updated to match.
- **Fix:** 2 string replacements to match the already-current fallback
  model. Confirmed via `git diff --stat` these lines were untouched by
  anything else this session before fixing them — logged separately rather
  than silently folded into this session's other changes. Full suite:
  142/142 passing.

### Validation debt — explicitly not rounded up to "done"
Per this session's own working rule (state what's ruled out vs. what's
deprioritized — don't round "didn't get to it" up to "fixed"):
- **P2.1 (full 30-question EVAL-002 harness, not a 2-question spot check):
  blocked, not run.** `tests/eval/run_eval.py`'s LLM-judge is deliberately
  pinned to a local Ollama instance (avoids the judge itself silently
  drifting fallback models mid-run) — confirmed via `curl` that Ollama isn't
  reachable on `localhost:11434` in this environment. Needs Ollama started
  (or the judge's pinning reconsidered, which would itself change what the
  eval methodology means) before this can run.
- **P2.2 (vanilla RAG's own baseline run 3x, not once, before treating "matches
  vanilla" as a ship gate): deferred, not run** — time budget, not blocked.
- **P2.3: the ALBERT chunking/content theories from the original folder-scoping
  investigation (table extraction, dilution) remain unverified, not ruled
  out.** Not silently dropped — just never directly tested against real
  chunk content this round.

---

## Setup & infrastructure

### Native Postgres install silently shadowed the Docker container
- **Problem:** SETUP-004's Postgres container appeared to work but wasn't
  actually being talked to.
- **Root cause:** a native Postgres install on the dev machine was already
  bound to host port 5432, silently intercepting connections meant for the
  Docker container.
- **Fix:** made the container's host port configurable (`POSTGRES_HOST_PORT`,
  default unchanged) instead of touching the existing native install.

### ChromaDB client/server protocol mismatch crashed startup
- **Problem:** app startup crashed with `KeyError('_type')` parsing Chroma's
  response.
- **Root cause:** the pinned `chromadb` Python client (0.5.x) didn't speak
  the same protocol as the `chromadb/chroma:latest` server image (1.0.0).
- **Fix:** bumped the client to `^1.0`, pinned the server image to
  `chromadb/chroma:1.0.0` instead of `:latest` (also closes a "no unpinned
  images" security checklist item).

### Repository.create()/delete() auto-committed, breaking multi-row atomicity
- **Problem:** a multi-row operation (e.g. Paper + ExtractionJob together)
  could leave an orphaned row if a later step failed.
- **Root cause:** each repository call committed independently instead of
  sharing one request-scoped transaction.
- **Fix:** repository methods now flush only; `get_db()`'s dependency owns
  the transaction — commits once on success, rolls back everything on any
  exception.

### Celery worker never registered the real ingestion task
- **Problem:** every dispatched ingestion task was rejected as "unregistered"
  on the worker process.
- **Root cause:** the worker starts via `celery -A src.tasks.celery_app` and
  never otherwise imports `ingest_task.py` — only the API process did (via
  the route), so the task was only ever registered on one of the two
  processes that needed it.
- **Fix:** added `include=[...]` to the Celery app config.

### Test DB fixture reused stale schema across runs
- **Problem:** a test DB created by an earlier run kept an old `job_status`
  enum forever, silently missing newly-added values.
- **Root cause:** the fixture only ever created tables/types that didn't
  exist yet — never dropped and recreated on a fresh session.
- **Fix:** drop and recreate the test DB every session instead of reusing
  leftovers.

### Neo4j async driver crashed across pytest's per-test event loops
- **Problem:** a connection pooled by one test crashed the next test with
  "got Future attached to a different loop" once tests hammered Neo4j back
  to back.
- **Root cause:** the async driver pools connections tied to the event loop
  that created them, but `pytest-anyio` gives every test function its own
  loop.
- **Fix:** a `close_neo4j_driver_after_test` fixture, opted into (not
  autouse — an autouse async fixture broke unrelated sync tests in the same
  directory).

### Alembic crashed on a DB password containing a literal `%`
- **Problem:** an `alembic/env.py` migration run crashed on this DB's own
  password.
- **Root cause:** `config.set_main_option()` runs the value through
  `configparser`'s interpolation, which rejects a raw `%` on `set`.
- **Fix:** escape the password as `%%` before storing — round-trips back to
  the correct literal value on the reads `env.py` already does afterward.

---

## LLM provider / quota handling

### Free-tier daily quotas are real and tight — single-provider design isn't viable
- **Problem:** a single multi-section paper's extraction could burn an
  entire free-tier provider's daily quota by itself, killing an in-progress
  job with no partial save.
- **Root cause:** Gemini's real measured cap was as low as ~20 requests/day
  for a given model (far stricter than any documented RPM limit); Groq's is
  ~100K tokens/day, org-shared across all configured keys, with unreliable
  recovery timing.
- **Fix:** `llm_client.py`'s `_KeyRing` walks forward across both keys
  *and* providers (Gemini → Groq → OpenRouter → Ollama, in that order) on
  a quota/overload error, never backward (a quota reset doesn't happen
  mid-process). Persists as a module-level singleton so a switch is
  remembered for the rest of the process's life — see the next entry for
  why that's also a footgun.

### Key-ring degradation is process-lifetime, not per-paper/per-request
- **Problem:** a second paper processed by the same long-running Celery
  worker inherited whatever fallback state the first paper's run pushed the
  ring to, even if that first failure was transient (a 503, a rate-limit
  window) rather than genuine daily-quota exhaustion.
- **Root cause:** the module-level `_key_ring` singleton is sticky for the
  whole worker process's lifetime, not scoped per paper.
- **Fix:** `reset_key_ring()`, called at the start of each ingestion
  pipeline run so every paper gets a fresh shot at the full provider chain.
  **Note:** this reset only happens on the ingestion path — the query-serving
  API path does not call it, so a backend process that degrades to a weak
  fallback model early stays on it for every subsequent user query until
  restarted. Not yet fixed; same shape as this session's Groq-413 finding.

### OpenRouter's free reasoning model burned its whole token budget on hidden reasoning
- **Problem:** an answer generated via OpenRouter's `nemotron` fallback was
  cut off mid-sentence.
- **Root cause:** the model reasons by default with no separate reasoning
  field — chain-of-thought narration lands directly in `message.content` and
  consumes the entire `max_tokens` budget before reaching the real answer.
- **Fix:** `extra_body.reasoning.enabled=false` on every OpenRouter call
  (OpenRouter's actual switch — distinct from Groq's `reasoning_effort`
  string); retry on `finish_reason == "length"`, same as the existing
  empty-content retry path; `generation_max_tokens` 2048 → 4096 for
  headroom.

### OpenRouter upstream 502s came back as a normal 200 with `choices=None`
- **Problem:** an unhandled `TypeError` silently killed an in-flight job
  with no partial save.
- **Root cause:** the openai SDK has nothing to catch here — OpenRouter's
  underlying model host can return a 200 with the real error buried in a
  non-standard `error` field instead of raising `HTTPStatusError`.
- **Fix:** treat an empty `choices` list exactly like any other retryable
  provider error — advance the key/provider ring first, back off only once
  every provider is exhausted.

### Groq's per-request token cap counts requested `max_tokens`, not actual usage
- **Problem:** a one-word prompt with `max_tokens=8192` still 413'd
  ("Requested 8265").
- **Root cause:** Groq's free tier caps a model at a fixed tokens/minute
  budget, and the check counts the *requested* `max_tokens`, not the
  prompt's real size.
- **Fix:** clamp `effective_max_tokens = min(max_tokens, 3000)` specifically
  when the active provider is Groq — left the caller's real budget intact
  for every other provider.

### An untruncated section blew a single extraction request past Groq's cap
- **Problem:** a real paper's extraction died mid-run with a 413.
- **Root cause:** no cap on raw section text before it reached the
  extraction prompt.
- **Fix:** `_truncate_sections()` (`_MAX_SECTION_CHARS=10,000`) in
  `pipeline.py`, applied before any extraction call.

### Client-side axios timeout was shorter than realistic backend latency
- **Problem:** a Chat/Compare query under quota contention would show a
  client-side error while the backend was still genuinely working toward an
  answer.
- **Root cause:** the timeout was tuned to an earlier, smaller observed
  worst-case — real quota contention (Gemini/Groq exhausted, fallback lands
  on a slower model) pushes real latency past whatever the timeout was last
  set to. Bumped twice already (60s → 120s → 240s) as the real observed
  ceiling kept moving.
- **Fix:** `frontend/src/services/api.ts`'s `timeout`, currently 240000ms.
  Treat this as a moving target, not a one-time fix — see this session's
  Groq-413 entry for the most recent bump and why.

---

## Ingestion pipeline

### Double-failure on a NUL byte orphaned a job forever
- **Problem:** ingesting a real paper (ELECTRA) got stuck at "parsing"
  forever with no error surfaced.
- **Root cause:** PyMuPDF extracted a literal NUL byte, which Postgres's
  UTF8 columns reject — and the pipeline's own error-recovery path then
  raised a *second*, unhandled exception (`PendingRollbackError`, then
  `MissingGreenlet` once rollback ordering was half-fixed) instead of
  cleanly marking the job FAILED.
- **Fix:** sanitize NUL bytes at the PDF-parsing source; roll back the
  session before any further read/write in the except blocks; capture
  `paper_id` as a plain string up front so no post-rollback attribute read
  is ever needed.

### Celery task time limit silently SIGKILLed real multi-section extractions
- **Problem:** every real multi-section paper ingestion died mid-extraction
  with no exception, stuck forever at `extracting_entities`.
- **Root cause:** a free-tier fallback model runs ~90-130s/call, and
  extraction makes 3 calls/section — a 7-section paper genuinely needs
  30-45 minutes, well past the original 600s task limit. Raised once to
  3600s, then again to 7200s once Ollama (which occasionally ignores stop
  tokens and fills its whole token budget) joined the fallback chain.
- **Fix:** `celery_app.py`'s `task_time_limit`/`task_soft_time_limit`,
  currently 7200s/7140s.

### Async engine/driver singletons crashed on a second ingestion in the same worker
- **Problem:** running two real ingestions back to back on the same forked
  Celery worker crashed the second one instantly.
- **Root cause:** both the SQLAlchemy async engine and the Neo4j driver are
  process-lifetime singletons whose pooled connections are tied to whichever
  asyncio event loop created them — but `asyncio.run()` gives every task a
  fresh loop.
- **Fix:** dispose the engine and close the driver at the end of every task.

### Cross-collection GraphRAG leak traced to bibliography sections being extracted as content
- **Problem:** querying a collection that excluded ELECTRA still answered an
  ELECTRA-specific question, citing ELECTRA's own paper.
- **Root cause:** "references"/"acknowledgments" sections were fed into
  entity/relation extraction like real content. A bibliography entry naming
  another paper reads enough like a sentence that the model occasionally
  extracted `INTRODUCES`/`USES_METHOD` from it, trivially "grounded" since
  the target's name is literally the cited title — confirmed live: T5's
  paper got `INTRODUCES → "Electra"` sourced from nothing but its own
  reference-list entry, and that single edge was the entire bridge
  connecting two otherwise-unrelated collections.
- **Fix:** `_drop_non_content_sections()` in `pipeline.py`, called before
  extraction. Related, found the same investigation: the cross-paper
  candidate list wasn't excluding a paper's own entity names, producing
  literal self-loops (`X EXTENDS X`) on reprocessing — fixed with
  `_exclude_own_name_candidates()`.

### Duplicate PDF uploads silently doubled a paper's graph data
- **Problem:** the same PDF uploaded twice (a second manual upload, a
  re-run seed script, two people uploading the same paper) created a second
  `Paper` row and re-ran the whole extraction pipeline, doubling that
  paper's node count in the graph — confirmed live with RoBERTa/ELECTRA.
- **Root cause:** no de-duplication check before writing.
- **Fix:** `papers.content_hash` column (+ unique constraint as the race
  backstop); `POST /ingest/upload` checks it before writing anything and
  returns a "duplicate" result pointing at the existing `paper_id` instead.

### Deleting a paper left "ghost citations" via shared entities
- **Problem:** a deleted paper's id remained citable through any surviving
  shared entity — confirmed live against 2 already-deleted papers, 154
  entities affected.
- **Root cause:** `graph_writer.py`'s `source_papers` Chroma metadata only
  ever grows, never shrinks.
- **Fix:** `DELETE_PAPER_CASCADE` now returns surviving (non-orphaned)
  neighbor ids; `deletion.py` strips the deleted paper's id from their
  `source_papers`. One-time live cleanup run for the already-affected data.

---

## Extraction quality

### Entity-resolution thresholds, as literally specified, never merged real duplicates
- **Problem:** neither of the ticket's own two acceptance-criteria examples
  ("BERT" vs "BERT-base"; "BERT" vs its own full expansion) would ever
  reach LLM verification — both would silently create duplicate entities.
- **Root cause:** measured against the real embedding model and a plain
  fuzzy ratio, both examples scored far below the specified thresholds
  (fuzzy ~0.62 vs a 0.85 bar; embedding cosine 0.57-0.64 vs a 0.90 bar).
- **Fix:** two targeted, boundary/stopword-aware pattern checks layered onto
  the fuzzy pass (a suffix-variant check for the common "BERT"/"BERT-base"
  ML-naming pattern, and an acronym-vs-expansion check) rather than just
  loosening thresholds broadly; embedding threshold recalibrated to 0.55
  off the real measured values.

### EVALUATES_ON's target entity was ambiguous and extracted inconsistently
- **Problem:** the model picked dataset vs. method as the edge's target
  inconsistently across papers.
- **Root cause:** the prompt didn't specify which entity type the edge
  should target.
- **Fix:** require `target=dataset` explicitly; moved "method" into edge
  properties instead.

### Cross-paper relation extraction over-linked to plausible-but-unnamed candidates
- **Problem:** the model linked to candidates like "LSTM" just because they
  topically fit and were in the candidate list, even when the source text
  never named anything specific.
- **Root cause:** the prompt allowed a "plausible category match," not just
  a specifically-named one.
- **Fix:** require the candidate be specifically named or unambiguously
  identified in the text.

### A false-positive fuzzy-match threshold let ungrounded INTRODUCES edges through
- **Problem:** "BERTBASE" matched against unrelated evidence text merely
  containing "BERT" scored 66.7 and slipped past the grounding check.
- **Root cause:** `rapidfuzz.partial_ratio`'s threshold (60) was too
  permissive for substring-overlap false positives.
- **Fix:** raised to 70; also added an explicit prompt rule that a
  replication/re-implementation study of an existing method is not an
  origination claim, even as the paper's primary subject.

### Author-line parsing swallowed email noise and numbered affiliations
- **Problem:** entity extraction saw email addresses and tokens like
  "1Google Research" as if they were real content/authors.
- **Root cause:** `pdf_parser.py` didn't strip email-block noise or filter
  numbered-affiliation tokens surviving a comma-split.
- **Fix:** strip email blocks before extraction; filter per split token
  (not just whole-line) for affiliation markers; fix multi-line/interleaved
  byline parsing.

---

## Retrieval

### Vanilla ChromaDB collections used L2 distance, not cosine
- **Problem:** similarity scores didn't match how sentence-transformer
  embeddings are meant to be compared, and wouldn't give a bounded score the
  hybrid scorer could later combine with graph distance/confidence.
- **Root cause:** Chroma's default distance metric is L2, not cosine.
- **Fix:** `metadata={"hnsw:space": "cosine"}` on collection creation.

### First live query measured 25.6s — 2.5x the latency budget
- **Problem:** a cold query blew the "<10s" acceptance criterion.
- **Root cause:** traced instead of accepted — the entire overage was a
  one-time sentence-transformers model load landing on whichever request
  happened to embed first (cold retrieval 10.5s vs. warm 0.02s).
- **Fix:** `embedder.warm_up()`, called from the app's startup lifespan —
  pays the cost once at deploy time. Re-verified live: 4.4s.

### Comparison-style questions starved raw chunk text out of context entirely
- **Problem:** a comparison question needing a paper's precise wording (not
  a fact the graph captured) got none of it.
- **Root cause:** `context_builder.py`'s ENTITIES/RELATIONSHIPS sections
  could consume the whole 8K token budget before any raw chunk text was
  added — a multi-hop/comparison question naturally pulls in more entities
  (2+ papers), eating the budget vanilla RAG's own context never had to
  compete for.
- **Fix:** reserve a 1500-token floor for chunks; trim lowest-ranked
  entities/relationships first to make room.

---

## Frontend

### Grid item's `min-height: auto` silently defeated internal scrolling
- **Problem:** the Compare page cut off GraphRAG's answer with no visible
  scrollbar, and made vanilla RAG's answer (genuinely present) look
  "missing."
- **Root cause:** a CSS grid item's default `min-height` is `auto`, which
  never lets it shrink below its content's natural height — so a panel's
  own `h-full` + `overflow-y-auto` never actually engaged; the box just grew
  past the outer `overflow-hidden` instead of scrolling internally.
- **Fix:** `min-h-0` on the grid and both panel wrappers.

### `onupdate=func.now()` needed an unawaited DB round-trip to read back
- **Problem:** reading a just-written row's `updated_at` during response
  serialization crashed with `MissingGreenlet`.
- **Root cause:** a DB-side `onupdate` expires the attribute post-flush;
  reading it outside an awaited context needs another round-trip.
- **Fix:** set `updated_at` explicitly in Python instead, matching this
  codebase's existing convention elsewhere.

### Cytoscape labels overlapped on dense/star-shaped subgraphs
- **Problem:** node labels visually collided in some layouts.
- **Root cause:** `nodeDimensionsIncludeLabels` was off, so the `cose`
  layout's collision avoidance ignored label width entirely.
- **Fix:** turned it on.

### Cytoscape's hardcoded colors were unreadable in dark mode
- **Problem:** label text, selection/highlight lines were invisible against
  a dark canvas.
- **Root cause:** Cytoscape draws to `<canvas>`, which can't react to a DOM
  class toggle on its own — a handful of colors were hardcoded assuming a
  light background.
- **Fix:** theme-aware color values in `GraphCanvas.tsx`, repainted via a
  pub-sub `onThemeChange()` subscription on toggle (entity/relationship fill
  colors were already fine on both backgrounds and left untouched).

---

## Known, documented, deliberately not fixed

Not bugs — decisions made and written down so they don't get "fixed" by
accident later:

- **Collections are a soft retrieval boundary, not hard isolation.** A
  shared entity with even one edge into a collection can pull its source
  paper's citation/content along with it. See README's Key Decisions
  section and `02_TECHNICAL_ARCHITECTURE.md` §5.2.1.
- **Exact-name entity match merges immediately, no LLM check.** Two
  same-type entities that happen to share an exact name but are genuinely
  unrelated would still auto-merge. Judged rare enough in an academic-paper
  corpus not to slow down the common case.
- **CONTRADICTS/CITES relations are extracted but never written to the
  graph** — both need claim-to-claim / paper-to-paper resolution-by-text
  infrastructure that doesn't exist yet.
