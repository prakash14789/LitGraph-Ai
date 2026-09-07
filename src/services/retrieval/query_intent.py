"""Query-intent classification — upstream of seed selection, decides which
retrieval strategy a query gets.

Root cause this exists to fix (live finding, 2026-09): "What methods does
DeBERTa's paper use?" is answerable as a countable graph property — every
USES_METHOD edge from one specific, already-known Paper node — but the
pipeline had exactly one retrieval strategy everywhere: embed the query,
rank everything by similarity, keep the top-K. That's the right tool for
open-ended/fuzzy questions, and the wrong one for enumerative/completeness
questions, because a short proper-noun entity name (e.g. "Adam", "UniLM")
embeds poorly against a full natural-language question relative to a
full-sentence Claim on the same topic — confirmed live: both sat at
graph_distance=1 with above-average edge confidence (0.95-0.97, higher
than most of what *did* survive) but ranked #134/#140 of 200 purely
because hybrid_scorer.py's vector_similarity term scored them ~0.04-0.05
against ~0.15-0.2+ for the Claim nodes that displaced them — nowhere near
the top_k=60 cutoff. No amount of raising top_k fixes this class of
question; it needs a different retrieval strategy, not a bigger K.

Heuristic, not an LLM call: this is a small, regular pattern
("all"/"every"/"list"/"how many"/"what"/"which" + a relation-shaped noun
like "methods"/"datasets"/"outperforms") — a classifier prompt would add
latency and (today's own live evidence) compete for the same scarce
free-tier LLM quota the actual answer needs. Checked first whether
anything adjacent already existed to reuse (src/services/agent/tools.py) —
it's a thin pass-through over the same retrieval pipeline, no query-intent
or routing logic of any kind, so there was nothing to extend.

Deliberately conservative: `enumerative` only fires when BOTH a trigger
word AND a recognized relation-type keyword are present. A bare "which"/
"how many" with no relation keyword (e.g. "which is better, X or Y")
falls through to the existing top-k path unchanged — this is what makes
the fix strictly additive/opt-in (see graph_retriever.py's
retrieve_subgraph_for_query): every query that doesn't match this narrow
shape is byte-for-byte the same code path as before, so the existing
multi-paper round-robin fix (vector_retriever.py) and relevance-scoring
fix (hybrid_scorer.py) have zero exposure to this change.
"""

import re
from dataclasses import dataclass

# Audit finding (2026-09): a paper's own quoted title can contain a trigger
# word — "How does DeBERTa's attention build on the mechanism introduced in
# 'Attention Is All You Need'?" matched bare "all" from inside the title
# quote, misclassifying a genuinely comparative two-paper question as
# enumerative. Pre-existing since this module's first version (the bare
# "all" trigger word), not introduced by the what/which broadening below —
# caught by actually running this real question through the classifier,
# not by reasoning about the regex in the abstract.
#
# First attempt at stripping the quote span was itself wrong, caught the
# same way (ran it, didn't just read it): a naive ['"][^'"]{12,}['"] used
# "DeBERTa's" own possessive apostrophe as the OPENING delimiter and
# greedily consumed everything up to the title's real opening quote as
# "quoted content" — deleting "build on...introduced in" along with it and
# silently zeroing out the relation keywords that made this a hard case in
# the first place. Fixed with lookaround: a quote character preceded or
# followed by a letter (`\w`) is a possessive apostrophe, never a title
# delimiter — "DeBERTa'" (preceded by "a") and "BERT's" (followed by "s")
# are both excluded from ever opening/closing a span, so only an apostrophe
# genuinely bounded by whitespace/punctuation (a real quote) counts.
# ponytail: still length-gated (12+ chars), not a real title parser — every
# real paper title in this domain is comfortably 20+ characters; a
# genuinely short quoted phrase that size would also get stripped, revisit
# if that turns out to matter in practice.
_QUOTED_SPAN_RE = re.compile(r"(?<!\w)['\"][^'\"]{12,}['\"](?!\w)")

_ENUMERATIVE_TRIGGER_RE = re.compile(
    # "what"/"which" bare, not tied to a following plural noun — live
    # finding auditing this: "What prior methods does DeBERTa build on?"
    # (arguably the single most natural phrasing of the exact question
    # this module exists to fix) didn't trigger at all under the original
    # "which \w+s"-only pattern, since it starts with "What", not "Which".
    # Safe to broaden: `enumerative` is still gated on a relation keyword
    # too (see classify_intent), and even a false-positive trigger is
    # absorbed by retrieve_subgraph_for_query's own fallback — an anchor
    # that doesn't resolve just falls through to the old top-k path, no
    # wrong answer risk, only a wasted cheap fulltext lookup. Deliberately
    # NOT adding bare "is"/"are"/"does" for yes/no existence questions
    # ("Does DeBERTa depend on Adam?", "Is UniLM one of the methods DeBERTa
    # uses?") — audited and rejected: it collides with REPORTS_RESULT's own
    # already-broad keyword set ("results?|claims?|reports?|findings?"),
    # and would misroute genuinely comparative questions like "Does
    # RoBERTa's training procedure result in better GLUE scores than
    # BERT?" into a single-anchor exhaustive fetch that drops BERT's half
    # entirely — a real regression, not a hypothetical one. Left as a
    # known, deliberately-unfixed gap (see query_intent's test suite).
    r"\b(all|every|list|enumerate|how many|what|which)\b",
    re.IGNORECASE,
)

# Keyword -> the _KNOWN_REL_TYPES entry (graph_retriever.py) it implies.
# Checked in order; a query can match more than one (e.g. "methods and
# datasets"), all matches are kept — retrieve_exhaustive then traverses
# every matched type in one query.
_REL_TYPE_KEYWORDS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bmethods?\b|\btechniques?\b|\bdepend\w*\b", re.IGNORECASE), "USES_METHOD"),
    (re.compile(r"\bdatasets?\b|\bbenchmarks?\b|\bevaluat\w*\b", re.IGNORECASE), "EVALUATES_ON"),
    (re.compile(r"\btrain(?:ed|ing)? on\b", re.IGNORECASE), "TRAINED_ON"),
    (re.compile(r"\bintroduc\w*\b|\bpropos\w*\b", re.IGNORECASE), "INTRODUCES"),
    (re.compile(r"\bextend\w*\b|\bbuilds? on\b", re.IGNORECASE), "EXTENDS"),
    (re.compile(r"\boutperform\w*\b|\bbeats?\b", re.IGNORECASE), "OUTPERFORMS"),
    (re.compile(r"\bdistill\w* from\b", re.IGNORECASE), "DISTILLED_FROM"),
    (
        re.compile(r"\bresults?\b|\bclaims?\b|\breports?\b|\bfindings?\b", re.IGNORECASE),
        "REPORTS_RESULT",
    ),
    (re.compile(r"\bauthors?\b|\bwrote\b|\bwritten by\b", re.IGNORECASE), "AUTHORED_BY"),
]


@dataclass
class QueryIntent:
    enumerative: bool
    # None means "don't restrict by type" (only reachable if enumerative
    # somehow fires with no keyword match — defensively kept, not expected
    # given the trigger+keyword AND above).
    relation_types: list[str] | None


def classify_intent(query: str) -> QueryIntent:
    unquoted = _QUOTED_SPAN_RE.sub(" ", query)
    relation_types = [rt for pattern, rt in _REL_TYPE_KEYWORDS if pattern.search(unquoted)] or None
    enumerative = bool(_ENUMERATIVE_TRIGGER_RE.search(unquoted)) and relation_types is not None
    return QueryIntent(enumerative=enumerative, relation_types=relation_types)
