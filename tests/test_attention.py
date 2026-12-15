from __future__ import annotations

from datetime import date

from archivist.attention import plan_attention_items
from archivist.models import (
    ActionItem,
    Deadline,
    FinancialDetail,
)
from tests.conftest import make_classification


def test_actionable_email_creates_action_item() -> None:
    classification = make_classification(
        action_items=[ActionItem(description="Submit document", due_date=date(2026, 12, 20))]
    )
    drafts = plan_attention_items(classification, "msg-1")
    assert len(drafts) == 1
    assert drafts[0].kind == "action"
    assert drafts[0].due_date == date(2026, 12, 20)


def test_newsletter_never_creates_attention() -> None:
    classification = make_classification(
        category="newsletter", importance="high", requires_attention=True
    )
    classification.finalize(
        provider="llm", model="m", version="v", review_threshold=0.55, subject="news"
    )
    assert plan_attention_items(classification, "msg-1") == []


def test_review_pending_email_does_not_create_attention_by_default() -> None:
    classification = make_classification(
        category="uncertain",
        confidence=0.3,
        action_items=[ActionItem(description="Maybe do this")],
    )
    assert classification.needs_review is True
    assert plan_attention_items(classification, "msg-1") == []
    assert plan_attention_items(classification, "msg-1", include_review_pending=True)


def test_deadline_duplicating_action_due_date_is_deduplicated() -> None:
    due = date(2026, 12, 20)
    classification = make_classification(
        action_items=[ActionItem(description="Pay invoice", due_date=due)],
        deadlines=[Deadline(description="Payment deadline", date_iso=due, date_text="20 Dec 2026")],
    )
    drafts = plan_attention_items(classification, "msg-1")
    assert [draft.kind for draft in drafts] == ["action"]


def test_financial_obligation_only() -> None:
    classification = make_classification(
        category="financial",
        action_items=[],
        financial_details=[
            FinancialDetail(amount=10, currency="USD", description="Refund", obligation=False),
            FinancialDetail(amount=42, currency="USD", description="Invoice", obligation=True),
        ],
    )
    drafts = plan_attention_items(classification, "msg-1")
    financial = [draft for draft in drafts if draft.kind == "financial"]
    assert len(financial) == 1
    assert financial[0].financial_amount == 42


def test_security_alert_creates_security_item_even_without_action() -> None:
    classification = make_classification(
        category="account_security",
        importance="critical",
        requires_action=False,
        action_items=[],
    )
    drafts = plan_attention_items(classification, "msg-1")
    assert drafts and drafts[0].kind == "security"


def test_item_keys_are_deterministic() -> None:
    classification = make_classification(action_items=[ActionItem(description="Do it")])
    first = plan_attention_items(classification, "msg-1")[0].item_key
    second = plan_attention_items(classification, "msg-1")[0].item_key
    assert first == second
    assert len(first) == 32


def test_item_key_is_stable_when_wording_changes() -> None:
    original = make_classification(action_items=[ActionItem(description="Pay invoice")])
    reworded = make_classification(action_items=[ActionItem(description="Settle the invoice")])
    assert (
        plan_attention_items(original, "msg-1")[0].item_key
        == plan_attention_items(reworded, "msg-1")[0].item_key
    )
