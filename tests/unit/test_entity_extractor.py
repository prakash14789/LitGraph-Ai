"""Unit tests for entity_extractor.extract_entities — mocked LLM (mock_llm_client),
no real API calls. Live prompt-quality verification against 5 real papers was
done separately during development (see docs/02_TECHNICAL_ARCHITECTURE.md)."""

import json

import pytest

from src.config import settings
from src.services.ingestion.entity_extractor import extract_entities

pytestmark = pytest.mark.anyio


def _response(methods=None, datasets=None, metrics=None, claims=None) -> str:
    return json.dumps(
        {
            "methods": methods or [],
            "datasets": datasets or [],
            "metrics": metrics or [],
            "claims": claims or [],
        }
    )


async def test_empty_section_returns_empty_without_calling_llm(mock_llm_client):
    result = extract_entities("introduction", "   ")
    assert result.methods == result.datasets == result.metrics == result.claims == []
    mock_llm_client.assert_not_called()


async def test_parses_valid_json_into_typed_entities(mock_llm_client):
    mock_llm_client.return_value = _response(
        methods=[
            {
                "name": "BERT",
                "description": "a transformer",
                "category": "proposed",
                "confidence": 0.95,
            }
        ],
        datasets=[{"name": "SQuAD", "domain": "NLP", "confidence": 0.9}],
        metrics=[
            {
                "name": "F1",
                "value": "93.2",
                "method": "BERT",
                "dataset": "SQuAD",
                "confidence": 0.85,
            }
        ],
        claims=[{"text": "BERT outperforms prior work.", "type": "RESULT", "confidence": 0.9}],
    )

    result = extract_entities("results", "BERT achieves 93.2 F1 on SQuAD.")

    assert result.methods[0].name == "BERT"
    assert result.methods[0].category == "proposed"
    assert result.datasets[0].name == "SQuAD"
    assert result.metrics[0].method == "BERT" and result.metrics[0].dataset == "SQuAD"
    assert result.claims[0].claim_type == "RESULT"


async def test_strips_markdown_code_fence(mock_llm_client):
    mock_llm_client.return_value = (
        "```json\n" + _response(methods=[{"name": "ResNet", "confidence": 0.9}]) + "\n```"
    )

    result = extract_entities("method", "We use ResNet as a backbone.")
    assert result.methods[0].name == "ResNet"


async def test_extracts_json_object_surrounded_by_prose(mock_llm_client):
    mock_llm_client.return_value = (
        "Sure, here is the JSON: "
        + _response(datasets=[{"name": "ImageNet", "confidence": 0.9}])
        + " Let me know if you need anything else."
    )

    result = extract_entities("experiments", "We evaluate on ImageNet.")
    assert result.datasets[0].name == "ImageNet"


async def test_filters_entities_below_confidence_threshold(mock_llm_client, monkeypatch):
    monkeypatch.setattr(settings, "entity_confidence_threshold", 0.5)
    mock_llm_client.return_value = _response(
        methods=[
            {"name": "confident-method", "confidence": 0.9},
            {"name": "unsure-method", "confidence": 0.2},
        ]
    )

    result = extract_entities("method", "We describe confident-method and unsure-method.")
    names = [m.name for m in result.methods]
    assert names == ["confident-method"]


async def test_drops_method_name_not_present_in_section_text(mock_llm_client):
    # FIX-7: an invented/merged name (e.g. OCR garbage like "JXLNet") never
    # appears verbatim in the section it was supposedly extracted from.
    mock_llm_client.return_value = _response(
        methods=[
            {"name": "XLNet", "confidence": 0.9},
            {"name": "JXLNet", "confidence": 0.9},
        ]
    )

    result = extract_entities("method", "We compare against XLNet as a baseline.")
    assert [m.name for m in result.methods] == ["XLNet"]


async def test_drops_claim_not_grounded_in_section_text(mock_llm_client):
    # FIX-8: a claim whose text doesn't plausibly trace back to the given
    # section (cross-paper/off-topic contamination) is dropped, not kept.
    mock_llm_client.return_value = _response(
        claims=[
            {"text": "Widgets improve throughput by 12%.", "type": "RESULT", "confidence": 0.9},
            {
                "text": "The court ruled in favor of the plaintiff in 1998.",
                "type": "RESULT",
                "confidence": 0.9,
            },
        ]
    )

    result = extract_entities("results", "Our widgets improve throughput by 12% over baseline.")
    assert [c.text for c in result.claims] == ["Widgets improve throughput by 12%."]


async def test_drops_claims_with_unrecognized_type(mock_llm_client):
    mock_llm_client.return_value = _response(
        claims=[
            {"text": "A valid result.", "type": "RESULT", "confidence": 0.9},
            {"text": "Not a real type.", "type": "SPECULATION", "confidence": 0.9},
        ]
    )

    result = extract_entities("discussion", "A valid result. Not a real type.")
    assert len(result.claims) == 1
    assert result.claims[0].text == "A valid result."


async def test_retries_once_on_unparseable_json_then_returns_empty(mock_llm_client):
    mock_llm_client.side_effect = ["not json at all", "still not json"]

    result = extract_entities("intro", "text")
    assert result.methods == result.datasets == result.metrics == result.claims == []
    assert mock_llm_client.call_count == 2


async def test_retry_recovers_if_second_attempt_is_valid(mock_llm_client):
    mock_llm_client.side_effect = [
        "garbage",
        _response(methods=[{"name": "GPT", "confidence": 0.9}]),
    ]

    result = extract_entities("intro", "We build on GPT.")
    assert result.methods[0].name == "GPT"


async def test_keeps_described_dataset_grounded_by_evidence_text(mock_llm_client):
    # EXTRACT-QUALITY Dataset asymmetry fix: a dataset with no proper name
    # gets an invented canonical name that can never be a verbatim substring
    # of the section (unlike a copied proper noun) — it must still survive
    # via its evidence_text being a real quote from the section.
    section = (
        "To maximize the accuracy on the phrase analogy task, we increased "
        "the amount of the training data by using a dataset with about 33 "
        "billion words."
    )
    mock_llm_client.return_value = _response(
        datasets=[
            {
                "name": "33-billion-word training corpus",
                "domain": "NLP",
                "confidence": 0.9,
                "evidence_text": "we increased the amount of the training data by "
                "using a dataset with about 33 billion words",
            }
        ]
    )

    result = extract_entities("method", section)
    assert [d.name for d in result.datasets] == ["33-billion-word training corpus"]


async def test_drops_dataset_with_ungrounded_name_and_evidence_text(mock_llm_client):
    # A dataset whose name AND evidence_text are both absent from the given
    # section (hallucinated, e.g. drawn from training-data recall of the
    # paper rather than the text actually provided) is still dropped.
    mock_llm_client.return_value = _response(
        datasets=[
            {
                "name": "ImageNet",
                "domain": "vision",
                "confidence": 0.9,
                "evidence_text": "the model was pretrained on ImageNet with over a "
                "million labeled images",
            }
        ]
    )

    result = extract_entities("method", "We describe our word embedding training setup.")
    assert result.datasets == []


async def test_missing_optional_fields_do_not_crash(mock_llm_client):
    mock_llm_client.return_value = json.dumps({"methods": [{"name": "bare method"}]})

    result = extract_entities("method", "text")
    # confidence defaults to 0.0, below any real threshold — dropped, not crashed
    assert result.methods == []
