from __future__ import annotations

import pytest

from archivist.errors import InvalidLLMOutput
from archivist.models import Classification, parse_classification


def test_valid_payload_round_trips() -> None:
    classification, warnings = parse_classification(
        {
            "primary_category": "action_required",
            "tags": ["financial", "deadline"],
            "importance": "high",
            "requires_attention": True,
            "requires_action": True,
            "confidence": 0.96,
            "summary": "A bill requiring payment.",
            "reasoning": "An explicit amount is due.",
            "action_items": [
                {"description": "Submit the document.", "due_date": "2026-12-20", "confidence": 0.93}
            ],
            "deadlines": [
                {
                    "description": "Payment deadline",
                    "date_iso": "2026-12-20",
                    "date_text": "20 December 2026",
                    "ambiguous": False,
                    "confidence": 0.9,
                }
            ],
            "financial_details": [
                {
                    "amount": 42.5,
                    "currency": "usd",
                    "description": "Invoice 42",
                    "due_date": "2026-12-20",
                    "obligation": True,
                    "confidence": 0.9,
                }
            ],
            "people": ["Alice"],
            "organizations": ["Example Org"],
            "reference_numbers": ["INV-42"],
            "suggested_follow_up": "Confirm payment posted.",
        }
    )
    assert warnings == []
    assert classification.primary_category == "action_required"
    assert classification.action_items[0].due_date.isoformat() == "2026-12-20"
    assert classification.financial_details[0].currency == "USD"
    assert classification.financial_details[0].obligation is True
    assert classification.confidence == 0.96


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("billing", "financial"), ("security", "account_security"), ("promo", "marketing")],
)
def test_category_aliases_are_normalized(raw: str, expected: str) -> None:
    classification, warnings = parse_classification(
        {"primary_category": raw, "importance": "high", "confidence": 0.9}
    )
    assert classification.primary_category == expected
    assert any("alias" in warning for warning in warnings)


def test_unknown_category_becomes_uncertain() -> None:
    classification, warnings = parse_classification(
        {"primary_category": "space_travel", "importance": "high", "confidence": 0.9}
    )
    assert classification.primary_category == "uncertain"
    assert any("unknown category" in warning for warning in warnings)


def test_missing_payload_or_category_is_invalid() -> None:
    with pytest.raises(InvalidLLMOutput):
        parse_classification([])
    with pytest.raises(InvalidLLMOutput):
        parse_classification({"importance": "high"})


def test_invalid_dates_and_amounts_are_dropped_not_invented() -> None:
    classification, warnings = parse_classification(
        {
            "primary_category": "deadline",
            "importance": "high",
            "confidence": 0.8,
            "action_items": [{"description": "Do it", "due_date": "next Tuesday"}],
            "deadlines": [{"description": "Bad", "date_iso": "2026-02-31"}],
            "financial_details": [
                {"amount": "not money", "currency": "bananas", "description": "Thing"}
            ],
        }
    )
    assert classification.action_items[0].due_date is None
    assert classification.deadlines == []
    assert classification.financial_details[0].amount is None
    assert classification.financial_details[0].currency is None
    assert any("due_date" in warning for warning in warnings)
    assert any("amount" in warning for warning in warnings)


def test_confidence_percent_and_importance_alias() -> None:
    classification, _ = parse_classification(
        {"primary_category": "legal", "importance": "urgent", "confidence": 96}
    )
    assert classification.confidence == 0.96
    assert classification.importance == "high"


def test_missing_confidence_and_importance_default_conservatively() -> None:
    classification, warnings = parse_classification({"primary_category": "informational"})
    assert classification.confidence == 0.5
    assert classification.importance == "low"
    assert classification.needs_review is False  # not finalized yet


def test_tags_are_filtered_and_deduplicated() -> None:
    classification, warnings = parse_classification(
        {
            "primary_category": "financial",
            "tags": ["financial", "billing", "made_up", "financial"],
            "importance": "medium",
            "confidence": 0.7,
        }
    )
    assert classification.tags == ["financial"]
    assert any("made_up" in warning for warning in warnings)


def test_amount_without_currency_is_flagged() -> None:
    classification, warnings = parse_classification(
        {
            "primary_category": "financial",
            "importance": "high",
            "confidence": 0.8,
            "financial_details": [{"amount": 10, "description": "Fee", "obligation": True}],
        }
    )
    assert classification.financial_details[0].currency is None
    assert any("without currency" in warning for warning in warnings)


def test_finalize_forces_noise_to_zero_attention() -> None:
    classification = Classification(
        primary_category="newsletter",
        importance="high",
        requires_attention=True,
        requires_action=True,
        confidence=0.9,
        action_items=[{"description": "Buy now"}],
    )
    classification.finalize(
        provider="llm", model="m", version="v", review_threshold=0.55, subject="Weekly"
    )
    assert classification.importance == "none"
    assert classification.requires_attention is False
    assert classification.action_items == []


def test_finalize_high_importance_requires_attention_and_review_threshold() -> None:
    classification = Classification(
        primary_category="financial",
        importance="critical",
        requires_attention=False,
        confidence=0.3,
    )
    classification.finalize(
        provider="llm", model="m", version="v", review_threshold=0.55, subject="Bill"
    )
    assert classification.requires_attention is True
    assert classification.needs_review is True
    assert classification.summary == "Bill"
