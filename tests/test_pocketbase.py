from __future__ import annotations

from datetime import date, datetime, timezone

from archivist.models import ActionItem, Classification, Deadline, FinancialDetail
from archivist.pocketbase import (
    ATTENTION_FIELDS,
    COLLECTION_SPECS,
    EMAIL_FIELDS,
    SYNC_FIELDS,
    attention_item_key,
    email_payload,
    processing_log_payload,
    to_pb_date,
)
from tests.conftest import make_classification, parsed_email


def test_pocketbase_date_format() -> None:
    moment = datetime(2026, 12, 20, 10, 30, 15, 123456, tzinfo=timezone.utc)
    assert to_pb_date(moment) == "2026-12-20 10:30:15.123Z"
    assert to_pb_date(date(2026, 12, 20)) == "2026-12-20 00:00:00.000Z"
    assert to_pb_date(None) == ""


def test_email_payload_is_bounded_and_complete() -> None:
    parsed = parsed_email(body="x" * 5000)
    parsed.attachments = []
    classification = make_classification(
        action_items=[ActionItem(description="Do it")],
        deadlines=[Deadline(description="Due", date_iso=date(2026, 12, 20))],
        financial_details=[FinancialDetail(amount=1, currency="USD", obligation=True)],
    )
    payload = email_payload(
        parsed,
        classification,
        archive_path="2026/12/msg-1",
        body_store_chars=100,
    )
    assert len(payload["body_text"]) == 100
    assert payload["body_html"] == ""
    assert payload["archive_path"] == "2026/12/msg-1"
    assert payload["gmail_message_id"] == parsed.gmail_message_id
    assert payload["primary_category"] == "action_required"
    assert payload["processing_status"] == "fetched"
    assert payload["action_items"][0]["description"] == "Do it"
    assert "raw_bytes" not in payload
    assert payload["body_hash"] == parsed.body_hash


def test_email_payload_without_classification_has_no_classifier_fields() -> None:
    payload = email_payload(parsed_email())
    assert "primary_category" not in payload
    assert payload["processing_status"] == "fetched"


def test_processing_log_redacts_secrets() -> None:
    payload = processing_log_payload(
        gmail_message_id="msg-1",
        event_type="classify",
        status="failed",
        error_message="failed with api_key=super-secret and password=hunter2",
    )
    assert "super-secret" not in payload["error_message"]
    assert "hunter2" not in payload["error_message"]


def test_attention_key_is_deterministic_and_scoped() -> None:
    first = attention_item_key("msg-1", "action", 0)
    second = attention_item_key("msg-1", "action", 0)
    third = attention_item_key("msg-2", "action", 0)
    fourth = attention_item_key("msg-1", "action", 1)
    assert first == second
    assert first != third
    assert first != fourth


def test_schema_declares_required_fields_and_unique_indexes() -> None:
    names = {field["name"] for field in EMAIL_FIELDS}
    for required in (
        "gmail_message_id",
        "body_hash",
        "processing_status",
        "needs_review",
        "classification_provider",
    ):
        assert required in names
    assert {field["name"] for field in ATTENTION_FIELDS} >= {"email", "item_key", "kind", "status"}
    assert {field["name"] for field in SYNC_FIELDS} >= {
        "account_email",
        "last_history_id",
        "initial_sync_complete",
        "backfill_offset",
    }
    indexes = " ".join(index for spec in COLLECTION_SPECS for index in spec["indexes"])
    assert "UNIQUE" in indexes
    assert "gmail_message_id" in indexes


def test_noise_classification_is_zeroed_before_persistence() -> None:
    classification = Classification(
        primary_category="marketing", importance="high", confidence=0.99, requires_attention=True
    )
    classification.finalize(
        provider="llm", model="m", version="v", review_threshold=0.55, subject="Sale"
    )
    payload = email_payload(parsed_email(), classification)
    assert payload["importance"] == "none"
    assert payload["requires_attention"] is False
