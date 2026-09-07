"""Unit tests for src.services.retrieval.query_intent — pure regex
classification, no DB/LLM needed. Covers the live bug this module exists to
fix: "what methods does DeBERTa's paper use" needs the exhaustive-traversal
path (graph_retriever.retrieve_exhaustive), not the usual similarity-ranked
top-k cut — see that module's docstring for the measured root cause."""

from src.services.retrieval.query_intent import classify_intent


def test_enumerative_uses_method_question():
    intent = classify_intent("What methods does the DeBERTa paper use? List all of them.")
    assert intent.enumerative is True
    assert intent.relation_types == ["USES_METHOD"]


def test_enumerative_multiple_relation_keywords():
    intent = classify_intent("List every dataset and method BERT evaluates on and uses.")
    assert intent.enumerative is True
    assert set(intent.relation_types) == {"USES_METHOD", "EVALUATES_ON"}


def test_open_ended_question_is_not_enumerative():
    intent = classify_intent("How does DeBERTa's attention mechanism work?")
    assert intent.enumerative is False


def test_comparison_question_without_relation_keyword_is_not_enumerative():
    # "which" alone (no recognized relation keyword) must NOT trigger the
    # exhaustive path — this is what keeps the fix strictly additive: any
    # query shape that doesn't match both a trigger word AND a relation
    # keyword takes the exact same code path as before this fix existed.
    intent = classify_intent("Which paper is better, BERT or RoBERTa?")
    assert intent.enumerative is False


def test_trigger_word_alone_without_relation_keyword_is_not_enumerative():
    intent = classify_intent("List everything interesting about this paper.")
    assert intent.enumerative is False


def test_how_many_trigger():
    intent = classify_intent("How many datasets does T5 evaluate on?")
    assert intent.enumerative is True
    assert intent.relation_types == ["EVALUATES_ON"]


# Audit pass (2026-09) — paraphrase coverage + regression check, run against
# the real classifier rather than reasoned about abstractly. See
# query_intent.py's own inline comments for why "is"/"are"/"does" were
# deliberately NOT added as bare triggers (REPORTS_RESULT collision risk)
# and why quoted spans are stripped before either regex runs.


def test_bare_what_trigger_catches_the_most_natural_phrasing():
    # The single most natural phrasing of the exact question this module
    # exists to fix — audit finding: didn't trigger under the original
    # "which \w+s"-only pattern, since it starts with "What".
    intent = classify_intent("What prior methods does DeBERTa build on?")
    assert intent.enumerative is True
    assert set(intent.relation_types) == {"USES_METHOD", "EXTENDS"}


def test_depend_on_keyword_without_a_trigger_word_stays_on_old_path():
    # "depend on" is now a recognized USES_METHOD synonym, but this
    # sentence still has no trigger word (no all/every/list/how many/what/
    # which) — confirms the AND-gate still holds after the keyword
    # addition, not just after the trigger addition.
    intent = classify_intent("Does DeBERTa depend on Adam?")
    assert intent.enumerative is False
    assert intent.relation_types == ["USES_METHOD"]


def test_list_dependencies_now_fires():
    intent = classify_intent("List DeBERTa's dependencies.")
    assert intent.enumerative is True
    assert intent.relation_types == ["USES_METHOD"]


def test_quoted_paper_title_does_not_leak_a_trigger_word():
    # Real audit failure: "Attention Is All You Need" quoted in-line
    # supplied a bare "all" match, misclassifying a genuinely comparative
    # two-paper question as enumerative.
    intent = classify_intent(
        "How does DeBERTa's disentangled attention mechanism build on the "
        "self-attention mechanism introduced in 'Attention Is All You Need'?"
    )
    assert intent.enumerative is False
    # The keywords outside the quote ("build on", "introduced") still
    # match — only the trigger word inside the quote gets stripped, not
    # the sentence's real content.
    assert set(intent.relation_types) == {"EXTENDS", "INTRODUCES"}


def test_quote_stripping_does_not_eat_content_between_a_possessive_and_a_title():
    # Regression for this audit's own first (wrong) attempt at the fix
    # above: a naive quote-strip used "DeBERTa's" own possessive apostrophe
    # as an opening delimiter and greedily consumed everything up to the
    # title's real opening quote, deleting "build on...introduced in"
    # along with it. Asserted directly against the stripping regex, not
    # just the end-to-end classification, so a future regression here
    # fails at the point it actually happens.
    from src.services.retrieval.query_intent import _QUOTED_SPAN_RE

    q = (
        "How does DeBERTa's disentangled attention mechanism build on the "
        "self-attention mechanism introduced in 'Attention Is All You Need'?"
    )
    match = _QUOTED_SPAN_RE.search(q)
    assert match.group() == "'Attention Is All You Need'"


def test_comparative_yes_no_question_with_result_keyword_stays_on_old_path():
    # Deliberately not fixed this pass (see query_intent.py's own comment):
    # bare "does"/"is"/"are" would collide with REPORTS_RESULT's broad
    # keyword set and misroute a genuinely comparative two-paper question
    # into a single-anchor exhaustive fetch that drops one paper entirely.
    intent = classify_intent(
        "Does RoBERTa's improved training procedure result in better GLUE scores than BERT?"
    )
    assert intent.enumerative is False
    assert intent.relation_types == ["REPORTS_RESULT"]
