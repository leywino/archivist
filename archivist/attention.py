"""Attention-item planning.

An email record is not an attention item. Only genuinely important or
actionable information produces an item, and routine noise never does.
Uncertain classifications stay in review until a human accepts them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .models import NOISE_CATEGORIES, Classification
from .pocketbase import attention_item_key, to_pb_date


@dataclass
class AttentionDraft:
    kind: str
    title: str
    description: str = ""
    importance: str = "medium"
    due_date: date | None = None
    due_text: str = ""
    financial_amount: float | None = None
    currency: str = ""
    confidence: float = 0.5
    metadata: dict[str, Any] = field(default_factory=dict)
    item_key: str = ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "item_key": self.item_key,
            "kind": self.kind,
            "title": self.title[:300],
            "description": self.description[:2000],
            "importance": self.importance,
            "due_date": to_pb_date(self.due_date),
            "due_text": self.due_text[:300],
            "financial_amount": self.financial_amount,
            "currency": self.currency,
            "status": "open",
            "source": self.metadata.get("source", "classifier"),
            "confidence": self.confidence,
            "metadata": self.metadata,
        }


def plan_attention_items(
    classification: Classification,
    gmail_message_id: str,
    *,
    source: str = "classifier",
    include_review_pending: bool = False,
) -> list[AttentionDraft]:
    """Derive at most a handful of deduplicated attention items."""
    if classification.needs_review and not include_review_pending:
        return []
    if classification.primary_category in NOISE_CATEGORIES:
        return []

    drafts: list[AttentionDraft] = []
    slots: dict[str, int] = {}

    def add(draft: AttentionDraft) -> None:
        ordinal = slots.get(draft.kind, 0)
        slots[draft.kind] = ordinal + 1
        draft.item_key = attention_item_key(gmail_message_id, draft.kind, ordinal)
        draft.metadata = {
            **draft.metadata,
            "source": source,
            "category": classification.primary_category,
            "provider": classification.provider,
        }
        if all(item.item_key != draft.item_key for item in drafts):
            drafts.append(draft)

    action_dates: set[date] = set()
    for action in classification.action_items:
        if action.due_date:
            action_dates.add(action.due_date)
        add(
            AttentionDraft(
                kind="action",
                title=action.description,
                description=action.description,
                importance=classification.importance,
                due_date=action.due_date,
                due_text=action.due_text or "",
                confidence=action.confidence,
            )
        )

    for deadline in classification.deadlines:
        if deadline.date_iso and deadline.date_iso in action_dates:
            continue
        title = deadline.description or "Stated deadline"
        add(
            AttentionDraft(
                kind="deadline",
                title=title,
                description=deadline.description or "",
                importance=classification.importance,
                due_date=deadline.date_iso,
                due_text=deadline.date_text or "",
                confidence=deadline.confidence,
                metadata={"ambiguous_date": deadline.ambiguous},
            )
        )
        if len(drafts) >= 8:
            break

    for detail in classification.financial_details:
        if detail.amount is None or not detail.obligation:
            continue
        currency = f" {detail.currency}" if detail.currency else ""
        title = detail.description or f"Payment due: {detail.amount:g}{currency}"
        add(
            AttentionDraft(
                kind="financial",
                title=title,
                description=detail.description or "",
                importance=classification.importance,
                due_date=detail.due_date,
                due_text=detail.due_text or "",
                financial_amount=detail.amount,
                currency=detail.currency or "",
                confidence=detail.confidence,
                metadata={"reference": detail.reference},
            )
        )

    if classification.primary_category == "account_security" and classification.importance in {
        "critical",
        "high",
    }:
        add(
            AttentionDraft(
                kind="security",
                title=classification.summary or "Account security notice",
                description=classification.reasoning,
                importance=classification.importance,
                confidence=classification.confidence,
            )
        )

    if not drafts and classification.requires_action:
        add(
            AttentionDraft(
                kind="action",
                title=classification.summary or "Action required",
                description=classification.reasoning,
                importance=classification.importance,
                confidence=classification.confidence,
            )
        )

    if (
        not drafts
        and classification.requires_attention
        and classification.importance in {"critical", "high"}
    ):
        add(
            AttentionDraft(
                kind="information",
                title=classification.summary or "Important information",
                description=classification.reasoning,
                importance=classification.importance,
                confidence=classification.confidence,
            )
        )

    return drafts[:8]
