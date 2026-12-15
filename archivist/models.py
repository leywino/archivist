"""Domain models shared by the pipeline, tests and CLI.

The LLM is untrusted. :func:`parse_classification` accepts arbitrary payloads
and either returns a validated :class:`Classification` (with warnings for
fields it had to repair) or raises :class:`InvalidLLMOutput` when the payload is
too broken to be useful. Missing facts are represented as ``None``/empty
collections — never invented.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .errors import InvalidLLMOutput

CATEGORIES: tuple[str, ...] = (
    "action_required",
    "deadline",
    "financial",
    "account_security",
    "education",
    "employment",
    "legal",
    "travel",
    "personal_important",
    "informational",
    "newsletter",
    "marketing",
    "notification",
    "spam_like",
    "uncertain",
)

IMPORTANCE_LEVELS: tuple[str, ...] = ("critical", "high", "medium", "low", "none")

PROCESSING_STATES: tuple[str, ...] = (
    "discovered",
    "fetched",
    "classified",
    "needs_review",
    "persisted",
    "duplicate",
    "failed",
    "retry_pending",
)

CATEGORY_ALIASES = {
    "billing": "financial",
    "invoice": "financial",
    "payment": "financial",
    "receipt": "financial",
    "security": "account_security",
    "account": "account_security",
    "fraud": "account_security",
    "school": "education",
    "university": "education",
    "job": "employment",
    "career": "employment",
    "recruitment": "employment",
    "government": "legal",
    "gov": "legal",
    "promotion": "marketing",
    "promo": "marketing",
    "advertisement": "marketing",
    "ads": "marketing",
    "news": "newsletter",
    "digest": "newsletter",
    "alert": "notification",
    "system": "notification",
    "personal": "personal_important",
    "important": "personal_important",
    "info": "informational",
    "spam": "spam_like",
    "other": "uncertain",
    "unknown": "uncertain",
}

IMPORTANCE_ALIASES = {
    "urgent": "high",
    "very_high": "critical",
    "moderate": "medium",
    "normal": "medium",
    "informational": "low",
    "info": "low",
    "spam": "none",
    "irrelevant": "none",
    "trivial": "none",
}

NOISE_CATEGORIES = frozenset({"newsletter", "marketing", "spam_like"})
CRITICAL_CATEGORIES = frozenset(
    {"account_security", "legal", "financial", "deadline", "action_required"}
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_or_none(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class AttachmentMeta:
    """Attachment provenance. Content is never executed and only downloaded on demand."""

    part_id: str
    filename: str
    mime_type: str
    size: int | None = None
    attachment_id: str | None = None
    disposition: str = "attachment"
    inline: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "part_id": self.part_id,
            "filename": self.filename,
            "mime_type": self.mime_type,
            "size": self.size,
            "attachment_id": self.attachment_id,
            "disposition": self.disposition,
            "inline": self.inline,
        }


@dataclass
class ParsedEmail:
    """A Gmail message parsed from its raw RFC 822 representation."""

    gmail_message_id: str
    gmail_thread_id: str
    label_ids: list[str] = field(default_factory=list)
    internal_date: datetime | None = None
    snippet: str = ""
    size_estimate: int | None = None
    history_id: str | None = None

    subject: str = ""
    sender: str = ""
    sender_name: str = ""
    recipients: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    reply_to: str = ""
    date: datetime | None = None
    date_header: str = ""
    message_id_header: str = ""
    in_reply_to: str = ""
    references: str = ""

    body_text: str = ""
    body_html: str = ""
    attachments: list[AttachmentMeta] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    defects: list[str] = field(default_factory=list)
    raw_bytes: bytes | None = field(default=None, repr=False)

    @property
    def sender_domain(self) -> str:
        if "@" not in self.sender:
            return ""
        return self.sender.rsplit("@", 1)[1].lower()

    @property
    def body_hash(self) -> str:
        material = (self.body_text or self.body_html or self.snippet).strip()
        return hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()

    def llm_excerpt(self, limit: int = 6000) -> str:
        body = self.body_text or self.snippet
        if len(body) > limit:
            body = body[:limit] + "\n[truncated]"
        return body


class ActionItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    description: str = Field(min_length=1, max_length=1000)
    due_date: date | None = None
    due_text: str | None = None
    confidence: float = 0.5
    source_text: str | None = None

    @field_validator("confidence")
    @classmethod
    def _confidence(cls, value: float) -> float:
        return _clamp(value)


class Deadline(BaseModel):
    model_config = ConfigDict(extra="ignore")

    description: str | None = Field(default=None, max_length=1000)
    date_iso: date | None = None
    date_text: str | None = None
    ambiguous: bool = False
    confidence: float = 0.5

    @field_validator("confidence")
    @classmethod
    def _confidence(cls, value: float) -> float:
        return _clamp(value)


class FinancialDetail(BaseModel):
    model_config = ConfigDict(extra="ignore")

    amount: float | None = None
    currency: str | None = None
    description: str | None = Field(default=None, max_length=1000)
    due_date: date | None = None
    due_text: str | None = None
    obligation: bool = False
    reference: str | None = None
    confidence: float = 0.5

    @field_validator("confidence")
    @classmethod
    def _confidence(cls, value: float) -> float:
        return _clamp(value)


class Classification(BaseModel):
    """Validated classification and extraction output."""

    model_config = ConfigDict(extra="ignore")

    primary_category: str
    tags: list[str] = Field(default_factory=list)
    importance: str = "low"
    requires_attention: bool = False
    requires_action: bool = False
    confidence: float = 0.5
    summary: str = ""
    reasoning: str = ""
    action_items: list[ActionItem] = Field(default_factory=list)
    deadlines: list[Deadline] = Field(default_factory=list)
    financial_details: list[FinancialDetail] = Field(default_factory=list)
    people: list[str] = Field(default_factory=list)
    organizations: list[str] = Field(default_factory=list)
    reference_numbers: list[str] = Field(default_factory=list)
    suggested_follow_up: str | None = None

    provider: str = "unknown"
    model: str = ""
    version: str = ""
    needs_review: bool = False
    validation_warnings: list[str] = Field(default_factory=list)

    @field_validator("primary_category")
    @classmethod
    def _category(cls, value: str) -> str:
        if value not in CATEGORIES:
            raise ValueError(f"unknown category {value!r}")
        return value

    @field_validator("importance")
    @classmethod
    def _importance(cls, value: str) -> str:
        if value not in IMPORTANCE_LEVELS:
            raise ValueError(f"unknown importance {value!r}")
        return value

    @field_validator("confidence")
    @classmethod
    def _confidence(cls, value: float) -> float:
        return _clamp(value)

    def finalize(
        self,
        *,
        provider: str,
        model: str,
        version: str,
        review_threshold: float,
        subject: str = "",
        warnings: list[str] | None = None,
    ) -> Classification:
        """Apply product rules that are independent of the classifier."""
        if warnings:
            self.validation_warnings = list(dict.fromkeys([*self.validation_warnings, *warnings]))
        self.provider = provider
        self.model = model
        self.version = version
        if not self.summary.strip():
            self.summary = (subject.strip() or "(no subject)")[:300]
        if not self.reasoning.strip():
            self.reasoning = "No classifier rationale was provided."[:500]

        if self.primary_category in NOISE_CATEGORIES:
            self.requires_attention = False
            self.requires_action = False
            self.importance = "none"
            self.action_items = []
            self.deadlines = []
            self.financial_details = []
        if self.importance in {"critical", "high"}:
            self.requires_attention = True
        if self.requires_action and self.importance == "none":
            self.importance = "low"
        self.needs_review = bool(
            self.confidence < review_threshold or self.primary_category == "uncertain"
        )
        return self


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.5
    if number > 1.0 and number <= 100.0:  # providers sometimes emit percentages
        number = number / 100.0
    return round(min(high, max(low, number)), 3)


def _text(value: Any, limit: int = 2000) -> str:
    if value is None:
        return ""
    if not isinstance(value, (str, int, float)):
        return ""
    return str(value).strip()[:limit]


def _string_list(value: Any, limit: int = 25, item_limit: int = 200) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            cleaned = item.strip()[:item_limit]
            if cleaned and cleaned not in out:
                out.append(cleaned)
        if len(out) >= limit:
            break
    return out


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "1"}:
            return True
        if lowered in {"false", "no", "0"}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_date(value: Any, warnings: list[str], label: str, text: str | None = None) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        warnings.append(f"ignored invalid {label}: not a date")
        return None
    raw = value.strip()
    # Accept a valid date embedded at the start of a longer string, e.g.
    # "2026-12-20 (estimated)". Reject ambiguous prose rather than guessing.
    candidate = raw[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", raw) else raw
    try:
        parsed = date.fromisoformat(candidate)
    except ValueError:
        warnings.append(f"ignored invalid {label}: {raw[:40]!r}")
        return None
    if not 1900 <= parsed.year <= 2200:
        warnings.append(f"ignored implausible {label}: {raw[:40]!r}")
        return None
    if text and not re.search(r"\b(19|20)\d{2}\b", text):
        warnings.append(f"{label} lacks an explicit year; treated as ambiguous")
    return parsed


def _as_amount(value: Any, warnings: list[str]) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        amount = float(value)
    elif isinstance(value, str):
        cleaned = re.sub(r"[^0-9.,-]", "", value)
        cleaned = cleaned.replace(",", "")
        try:
            amount = float(cleaned)
        except ValueError:
            warnings.append(f"ignored invalid amount: {value!r}")
            return None
    else:
        warnings.append("ignored invalid amount: unexpected type")
        return None
    if amount != amount or abs(amount) > 1e12:  # NaN or absurd
        warnings.append("ignored implausible amount")
        return None
    return round(amount, 2)


def _as_currency(value: Any, warnings: list[str]) -> str | None:
    text = _text(value, 8)
    if not text:
        return None
    if re.fullmatch(r"[A-Za-z]{3}", text):
        return text.upper()
    if text in {"$", "€", "£", "¥", "₹"}:
        return text
    warnings.append(f"ignored unrecognized currency: {text!r}")
    return None


def parse_classification(payload: Any) -> tuple[Classification, list[str]]:
    """Validate and repair an untrusted classifier payload.

    Returns the model plus human-readable validation warnings. Raises
    :class:`InvalidLLMOutput` only when no usable category is present.
    """
    warnings: list[str] = []
    if not isinstance(payload, dict):
        raise InvalidLLMOutput("classification payload is not a JSON object")

    raw_category = _text(payload.get("primary_category"), 50).lower().replace("-", "_").replace(" ", "_")
    if not raw_category:
        raise InvalidLLMOutput("classification payload has no primary_category")
    if raw_category in CATEGORY_ALIASES:
        raw_category = CATEGORY_ALIASES[raw_category]
        warnings.append("normalized category alias")
    if raw_category not in CATEGORIES:
        warnings.append(f"unknown category {raw_category!r} mapped to uncertain")
        raw_category = "uncertain"

    importance = _text(payload.get("importance"), 20).lower()
    if importance in IMPORTANCE_ALIASES:
        importance = IMPORTANCE_ALIASES[importance]
        warnings.append("normalized importance alias")
    if importance not in IMPORTANCE_LEVELS:
        if importance:
            warnings.append(f"unknown importance {importance!r}")
        importance = "medium" if _as_bool(payload.get("requires_attention")) else "low"

    tags: list[str] = []
    for tag in _string_list(payload.get("tags")):
        key = tag.lower().replace("-", "_").replace(" ", "_")
        key = CATEGORY_ALIASES.get(key, key)
        if key in CATEGORIES and key not in tags:
            tags.append(key)
        elif key:
            warnings.append(f"dropped unknown tag {tag!r}")

    action_items: list[ActionItem] = []
    for index, item in enumerate(payload.get("action_items") or []):
        if not isinstance(item, dict):
            warnings.append("dropped non-object action item")
            continue
        description = _text(item.get("description"), 1000)
        if not description:
            warnings.append("dropped action item without description")
            continue
        due_text = _text(item.get("due_date_text") or item.get("due_text"), 200) or None
        due = _as_date(item.get("due_date"), warnings, f"action_items[{index}].due_date", due_text)
        action_items.append(
            ActionItem(
                description=description,
                due_date=due,
                due_text=due_text,
                confidence=_clamp(item.get("confidence", 0.5)),
                source_text=_text(item.get("source_text"), 500) or None,
            )
        )

    deadlines: list[Deadline] = []
    for index, item in enumerate(payload.get("deadlines") or []):
        if not isinstance(item, dict):
            warnings.append("dropped non-object deadline")
            continue
        date_text = _text(item.get("date_text") or item.get("date"), 200) or None
        date_iso = _as_date(
            item.get("date_iso") or item.get("date"), warnings, f"deadlines[{index}].date", date_text
        )
        description = _text(item.get("description"), 1000) or None
        if not date_iso and not date_text:
            warnings.append("dropped deadline without date")
            continue
        ambiguous = _as_bool(item.get("ambiguous"), default=bool(date_text and not date_iso))
        if date_text and not re.search(r"\b(19|20)\d{2}\b", date_text):
            ambiguous = True
        deadlines.append(
            Deadline(
                description=description,
                date_iso=date_iso,
                date_text=date_text,
                ambiguous=ambiguous,
                confidence=_clamp(item.get("confidence", 0.5)),
            )
        )

    financial: list[FinancialDetail] = []
    for index, item in enumerate(payload.get("financial_details") or []):
        if not isinstance(item, dict):
            warnings.append("dropped non-object financial detail")
            continue
        amount = _as_amount(item.get("amount"), warnings)
        currency = _as_currency(item.get("currency"), warnings)
        if amount is None and not _text(item.get("description"), 200):
            warnings.append("dropped empty financial detail")
            continue
        if amount is not None and currency is None:
            warnings.append(f"financial_details[{index}] has an amount without currency")
        due_text = _text(item.get("due_date_text") or item.get("due_text"), 200) or None
        financial.append(
            FinancialDetail(
                amount=amount,
                currency=currency,
                description=_text(item.get("description"), 1000) or None,
                due_date=_as_date(
                    item.get("due_date"), warnings, f"financial_details[{index}].due_date", due_text
                ),
                due_text=due_text,
                obligation=_as_bool(item.get("obligation")),
                reference=_text(item.get("reference"), 200) or None,
                confidence=_clamp(item.get("confidence", 0.5)),
            )
        )

    classification = Classification(
        primary_category=raw_category,
        tags=tags,
        importance=importance,
        requires_attention=_as_bool(payload.get("requires_attention")),
        requires_action=_as_bool(payload.get("requires_action")),
        confidence=_clamp(payload.get("confidence", 0.5)),
        summary=_text(payload.get("summary"), 1000),
        reasoning=_text(payload.get("reasoning"), 2000),
        action_items=action_items,
        deadlines=deadlines,
        financial_details=financial,
        people=_string_list(payload.get("people")),
        organizations=_string_list(payload.get("organizations")),
        reference_numbers=_string_list(payload.get("reference_numbers")),
        suggested_follow_up=_text(payload.get("suggested_follow_up"), 500) or None,
        validation_warnings=warnings,
    )
    return classification, warnings


@dataclass
class SyncStats:
    """Counters for one synchronization run."""

    discovered: int = 0
    processed: int = 0
    persisted: int = 0
    duplicates: int = 0
    needs_review: int = 0
    failed: int = 0
    skipped: int = 0
    attention_items: int = 0
    llm_failures: int = 0
    archive_only: int = 0
    duration_ms: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "discovered": self.discovered,
            "processed": self.processed,
            "persisted": self.persisted,
            "duplicates": self.duplicates,
            "needs_review": self.needs_review,
            "failed": self.failed,
            "skipped": self.skipped,
            "attention_items": self.attention_items,
            "llm_failures": self.llm_failures,
            "archive_only": self.archive_only,
            "duration_ms": self.duration_ms,
        }
