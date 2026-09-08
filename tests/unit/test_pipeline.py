"""Unit test for src.services.ingestion.pipeline's pure helpers — no DB/LLM/
Neo4j needed. Covers the live bug found during EVAL-001: raw section text
was passed into extraction prompts completely untruncated, and one
oversized (likely mis-parsed) section blew past Groq's per-request token
cap and crashed the whole paper's extraction with no way to resume."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.services.ingestion import pipeline
from src.services.ingestion.entity_extractor import (
    ExtractedClaim,
    ExtractedDataset,
    ExtractedMethod,
    SectionExtraction,
)
from src.services.ingestion.entity_resolver import ResolutionResult
from src.services.ingestion.pipeline import (
    _MAX_SECTION_CHARS,
    _TARGET_TYPE_BY_REL,
    _check_dataset_coverage,
    _dedupe_claims,
    _drop_conflicting_trained_on,
    _drop_non_content_sections,
    _drop_title_and_trivial_claims,
    _exclude_own_name_candidates,
    _is_introduces_grounded,
    _strip_title_from_preamble,
    _truncate_sections,
)
from src.services.ingestion.relation_extractor import ExtractedRelation

pytestmark = pytest.mark.anyio


def test_truncate_sections_leaves_short_sections_untouched():
    sections = {"abstract": "short text", "intro": "a" * 100}
    assert _truncate_sections(sections) == sections


def test_truncate_sections_caps_oversized_sections():
    sections = {"model": "x" * (_MAX_SECTION_CHARS + 500)}
    result = _truncate_sections(sections)
    assert len(result["model"]) == _MAX_SECTION_CHARS + len("\n[truncated]")
    assert result["model"].startswith("x" * _MAX_SECTION_CHARS)
    assert result["model"].endswith("[truncated]")


# --- EVAL-002 follow-up: references/acknowledgments never fed to extraction


def test_drop_non_content_sections_removes_references_and_acknowledgments():
    sections = {
        "abstract": "we propose a new method",
        "references": "Kevin Clark et al. Electra: Pre-training text encoders. 2020.",
        "acknowledgments": "We thank our colleagues for helpful discussions.",
        "acknowledgements": "We thank our colleagues for helpful discussions.",
    }
    result = _drop_non_content_sections(sections)
    assert result == {"abstract": "we propose a new method"}


def test_drop_non_content_sections_leaves_other_sections_untouched():
    sections = {"abstract": "x", "introduction": "y", "conclusion": "z"}
    assert _drop_non_content_sections(sections) == sections


# --- EVAL-002 follow-up: cross-paper candidates never include this paper's
# --- own entities (closes the live X-EXTENDS-X self-loop bug)


def test_exclude_own_name_candidates_drops_matching_names():
    candidates = [("WebText", "Dataset"), ("BERT", "Method"), ("GPT-2", "Method")]
    result = _exclude_own_name_candidates(candidates, {"webtext", "bert"})
    assert result == [("GPT-2", "Method")]


def test_exclude_own_name_candidates_keeps_all_when_no_overlap():
    candidates = [("Transformer", "Method"), ("SQuAD", "Dataset")]
    assert _exclude_own_name_candidates(candidates, {"electra"}) == candidates


# --- EXTRACT-QUALITY Step 6: dataset-coverage observability backstop


def test_check_dataset_coverage_warns_on_zero_datasets_with_hint_text():
    sections = {"method": "we trained on a dataset with about 33 billion words"}
    extractions = {"method": SectionExtraction()}  # zero datasets extracted
    with patch("src.services.ingestion.pipeline.logger") as mock_logger:
        _check_dataset_coverage(sections, extractions, "paper-1")
    mock_logger.warning.assert_called_once_with(
        "pipeline.datasets_undetected", paper_id="paper-1", hint_sections=["method"]
    )


def test_check_dataset_coverage_silent_when_a_dataset_was_extracted():
    sections = {"method": "we trained on a dataset with about 33 billion words"}
    extractions = {
        "method": SectionExtraction(
            datasets=[ExtractedDataset(name="Corpus X", domain="NLP", confidence=0.9)]
        )
    }
    with patch("src.services.ingestion.pipeline.logger") as mock_logger:
        _check_dataset_coverage(sections, extractions, "paper-1")
    mock_logger.warning.assert_not_called()


def test_check_dataset_coverage_silent_when_no_hint_text():
    sections = {"discussion": "participants completed the questionnaire in one session"}
    extractions = {"discussion": SectionExtraction()}
    with patch("src.services.ingestion.pipeline.logger") as mock_logger:
        _check_dataset_coverage(sections, extractions, "paper-1")
    mock_logger.warning.assert_not_called()


def test_exclude_own_name_candidates_is_case_and_whitespace_insensitive():
    candidates = [("  WebText  ", "Dataset")]
    assert _exclude_own_name_candidates(candidates, {"webtext"}) == []


# --- EVAL-002 fix 1: email-block noise stripped from preamble -----------


def test_strip_title_from_preamble_removes_title_and_email_block():
    sections = {
        "preamble": "My Great Paper Title\n"
        "{victor, lysandre, julien}@huggingface.co\nAbstract text.",
    }
    result = _strip_title_from_preamble(sections, "My Great Paper Title")
    assert "My Great Paper Title" not in result["preamble"]
    assert "@huggingface.co" not in result["preamble"]
    assert "victor" not in result["preamble"]


def test_strip_title_from_preamble_removes_bare_email_without_title():
    sections = {"preamble": "contact: jane.doe@university.edu for details"}
    result = _strip_title_from_preamble(sections, None)
    assert "@" not in result["preamble"]


# --- EVAL-002 fix 2: within-paper claim dedup ----------------------------


def test_dedupe_claims_drops_near_duplicate_keeping_longer():
    extractions = {
        "abstract": SectionExtraction(
            claims=[
                ExtractedClaim(
                    text="Our model achieves 92 F1.", claim_type="RESULT", confidence=0.9
                )
            ]
        ),
        "conclusion": SectionExtraction(
            claims=[
                ExtractedClaim(
                    text="Our model achieves 92 F1 on the test set.",
                    claim_type="RESULT",
                    confidence=0.9,
                )
            ]
        ),
    }
    with patch("src.services.ingestion.pipeline.embed", return_value=[[1.0, 0.0], [1.0, 0.01]]):
        _dedupe_claims(extractions)
    remaining = [c.text for ext in extractions.values() for c in ext.claims]
    assert remaining == ["Our model achieves 92 F1 on the test set."]


def test_dedupe_claims_keeps_distinct_claims():
    extractions = {
        "abstract": SectionExtraction(
            claims=[ExtractedClaim(text="A", claim_type="RESULT", confidence=0.9)]
        ),
        "conclusion": SectionExtraction(
            claims=[ExtractedClaim(text="B", claim_type="RESULT", confidence=0.9)]
        ),
    }
    with patch("src.services.ingestion.pipeline.embed", return_value=[[1.0, 0.0], [0.0, 1.0]]):
        _dedupe_claims(extractions)
    remaining = [c.text for ext in extractions.values() for c in ext.claims]
    assert len(remaining) == 2


# --- EVAL-002 fix 4: title-match / trivial-fragment claim backstop -------


def test_drop_title_and_trivial_claims_drops_title_match():
    extractions = {
        "preamble": SectionExtraction(
            claims=[
                ExtractedClaim(
                    text="Efficient Estimation of Word Representations",
                    claim_type="RESULT",
                    confidence=0.9,
                ),
                ExtractedClaim(
                    text="Our approach improves accuracy by 5 points over the baseline.",
                    claim_type="RESULT",
                    confidence=0.9,
                ),
            ]
        ),
    }
    _drop_title_and_trivial_claims(extractions, "Efficient Estimation of Word Representations")
    remaining = [c.text for c in extractions["preamble"].claims]
    assert remaining == ["Our approach improves accuracy by 5 points over the baseline."]


def test_drop_title_and_trivial_claims_drops_short_verbless_fragment():
    extractions = {
        "results": SectionExtraction(
            claims=[
                ExtractedClaim(
                    text="Model Architecture Overview", claim_type="RESULT", confidence=0.9
                ),
                ExtractedClaim(
                    text="Results are shown in Table 2.", claim_type="RESULT", confidence=0.9
                ),
            ]
        ),
    }
    _drop_title_and_trivial_claims(extractions, None)
    remaining = [c.text for c in extractions["results"].claims]
    assert remaining == ["Results are shown in Table 2."]


# --- EVAL-002 fix 3: DISTILLED_FROM enforced as a Method-typed target ----


def test_distilled_from_targets_method():
    assert _TARGET_TYPE_BY_REL["DISTILLED_FROM"] == "Method"


# --- EVAL-002 FIX C backstop: INTRODUCES target must be grounded in its
# own evidence_text -------------------------------------------------------


def _relation(relation_type, target, evidence_text, source="paper", **props):
    return ExtractedRelation(
        relation_type=relation_type,
        source=source,
        target=target,
        evidence_text=evidence_text,
        confidence=0.9,
        properties=props,
    )


def test_introduces_grounded_when_target_named_in_evidence():
    r = _relation("INTRODUCES", "RoBERTa", "We call our approach RoBERTa.")
    assert _is_introduces_grounded(r)


def test_introduces_not_grounded_when_evidence_never_mentions_target():
    # Live finding: evidence about a *different* result got attached to an
    # unrelated target name the model appears to have pulled from elsewhere.
    r = _relation(
        "INTRODUCES", "BERTBASE", "Our best model achieves state-of-the-art results on GLUE."
    )
    assert not _is_introduces_grounded(r)


def test_introduces_not_grounded_on_shared_substring_without_full_name():
    # Live finding (ALBERT/RoBERTa reprocess): "BERTBASE" partial-ratio's to
    # 66.7 against text that only contains "BERT" as part of an unrelated
    # word ("DistilBERT") — well past the naive 50.0 floor a plain "different
    # text" case scores, so the threshold has to clear this too, not just
    # completely-unrelated text.
    r = _relation("INTRODUCES", "BERTBASE", "DistilBERT, a distilled version of BERT.")
    assert not _is_introduces_grounded(r)


# --- EVAL-002 FIX D backstop: TRAINED_ON dropped when the same pair also
# gets EVALUATES_ON in this run --------------------------------------------


def test_drop_conflicting_trained_on_removes_trained_on_when_pair_also_evaluated():
    trained = _relation("TRAINED_ON", "SST-2", "Our model is trained on SST-2.")
    evaluated = _relation("EVALUATES_ON", "SST-2", "Our model achieves 91.2 on SST-2.")
    entries = [(trained, "paper-1", "dataset-1"), (evaluated, "paper-1", "dataset-1")]

    kept = _drop_conflicting_trained_on(entries)

    assert [r.relation_type for r, _, _ in kept] == ["EVALUATES_ON"]


def test_drop_conflicting_trained_on_keeps_trained_on_for_a_different_dataset():
    trained = _relation("TRAINED_ON", "Wikipedia", "Pretrained on Wikipedia.")
    evaluated = _relation("EVALUATES_ON", "SST-2", "Our model achieves 91.2 on SST-2.")
    entries = [(trained, "paper-1", "dataset-1"), (evaluated, "paper-1", "dataset-2")]

    kept = _drop_conflicting_trained_on(entries)

    assert {r.relation_type for r, _, _ in kept} == {"TRAINED_ON", "EVALUATES_ON"}


async def test_write_graph_survives_one_section_extraction_failure():
    """Live bug (2026-09-05): extract_entities() exhausting every LLM
    provider on ONE section used to raise out of _write_graph() entirely —
    discarding every OTHER section's already-successful extraction, and
    even skipping the paper's own node (write_paper() only runs after this
    loop finishes). Confirmed live: a real paper with 7 good sections and 1
    bad one landed with zero graph nodes, not even itself. A failing
    section must now just contribute nothing, like a genuinely empty one."""
    paper = SimpleNamespace(
        id=uuid.uuid4(),
        title="Test Paper",
        authors=["A. Author"],
        year=None,
        venue=None,
        abstract=None,
        collection_id=None,
        sections={"good": "some real section text", "bad": "a section whose LLM call dies"},
    )
    job = SimpleNamespace(status=None, entities_found=0, relations_found=0)
    session = AsyncMock()

    good_extraction = SectionExtraction(
        methods=[ExtractedMethod(name="Widget", description="d", category="c", confidence=0.9)]
    )
    resolution = ResolutionResult(
        decision="create",
        matched_id=None,
        canonical_name="Widget",
        aliases=[],
        description="d",
        method="none",
        rationale="new entity",
    )

    def fake_extract_entities(section_name, _text):
        if section_name == "bad":
            raise RuntimeError("all providers exhausted")
        return good_extraction

    with (
        patch.object(pipeline.extraction_cache, "load", return_value=None),
        patch.object(pipeline.extraction_cache, "save"),
        patch.object(pipeline, "extract_entities", side_effect=fake_extract_entities),
        patch.object(pipeline, "extract_intra_paper_relations", return_value=[]),
        patch.object(pipeline, "extract_cross_paper_relations", return_value=[]),
        patch.object(pipeline, "fetch_candidate_entities", new=AsyncMock(return_value=[])),
        patch.object(pipeline, "write_paper", new=AsyncMock(return_value="paper-node")),
        patch.object(pipeline, "write_authors", new=AsyncMock(return_value=[])),
        patch.object(pipeline, "resolve_entity", return_value=resolution),
        patch.object(
            pipeline, "write_named_entity", new=AsyncMock(return_value="entity-node")
        ) as write_named_entity,
        patch.object(pipeline, "write_claim", new=AsyncMock(return_value="claim-node")),
        patch.object(pipeline, "write_relationship", new=AsyncMock()),
    ):
        await pipeline._write_graph(session, job, paper)  # must not raise

    # The "good" section's entity still got resolved and written despite
    # the "bad" section's extraction blowing up.
    write_named_entity.assert_called_once()
    assert job.entities_found == 1
