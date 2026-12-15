from __future__ import annotations

from datetime import date

import pytest

from archivist.attention import plan_attention_items
from archivist.errors import LLMUnavailable, PocketBaseError, SyncLocked
from archivist.lock import sync_lock
from archivist.models import ActionItem, FinancialDetail
from archivist.pipeline import ArchivistService, ProcessingError, classification_from_record
from tests.conftest import (
    FakeGmail,
    FakeLLM,
    FakePocketBase,
    make_classification,
    parsed_email,
)


def build_service(config, messages, *, llm=None, pb=None):
    return ArchivistService(
        config,
        gmail=FakeGmail(messages),
        pocketbase=pb or FakePocketBase(),
        llm=llm or FakeLLM(),
    )


def test_important_email_becomes_record_and_attention_item(config) -> None:
    message = parsed_email(subject="Invoice due", body="Pay 42 USD by 2026-12-20.")
    llm = FakeLLM(
        make_classification(
            category="financial",
            importance="high",
            action_items=[ActionItem(description="Pay invoice", due_date=date(2026, 12, 20))],
            financial_details=[
                FinancialDetail(amount=42, currency="USD", obligation=True, description="Invoice")
            ],
        )
    )
    service = build_service(config, [message], llm=llm)
    result = service.process_message("msg-1")
    assert result.status == "persisted"
    record = service.pb.get_email("msg-1")
    assert record is not None
    assert record["processing_status"] == "persisted"
    assert record["primary_category"] == "financial"
    assert record["classification_provider"] == "llm"
    assert service.pb.collections["archivist_attention_items"]
    kinds = {item["kind"] for item in service.pb.collections["archivist_attention_items"]}
    assert {"action", "financial"} <= kinds
    assert result.attention == 2
    archive = config.archive_dir / record["archive_path"]
    assert (archive / "body.txt").exists()


def test_newsletter_creates_no_attention_item(config) -> None:
    message = parsed_email(
        subject="Weekly newsletter",
        body="Unsubscribe. Shop now for 50% off.",
        headers={"List-Unsubscribe": "<https://example.com/u>"},
    )
    llm = FakeLLM(make_classification(category="newsletter", importance="none", confidence=0.9))
    service = build_service(config, [message], llm=llm)
    result = service.process_message("msg-1")
    assert result.status == "persisted"
    assert result.attention == 0
    assert service.pb.collections["archivist_attention_items"] == []
    assert service.pb.get_email("msg-1")["importance"] == "none"


def test_uncertain_message_enters_review_without_attention(config) -> None:
    message = parsed_email()
    llm = FakeLLM(make_classification(category="uncertain", confidence=0.3))
    service = build_service(config, [message], llm=llm)
    result = service.process_message("msg-1")
    assert result.status == "needs_review"
    record = service.pb.get_email("msg-1")
    assert record["needs_review"] is True
    assert service.pb.collections["archivist_attention_items"] == []


def test_duplicate_body_does_not_duplicate_attention(config) -> None:
    first = parsed_email("msg-a", body="Identical content")
    second = parsed_email("msg-b", body="Identical content")
    service = build_service(config, [first, second])
    first_result = service.process_message("msg-a")
    second_result = service.process_message("msg-b")
    assert first_result.status == "persisted"
    assert second_result.status == "duplicate"
    assert second_result.duplicate_of != ""
    duplicate = service.pb.get_email("msg-b")
    assert duplicate["processing_status"] == "duplicate"
    assert duplicate["duplicate_of"] == first_result.record_id
    assert len(service.pb.collections["archivist_attention_items"]) == 1


def test_reprocessing_same_message_is_idempotent(config) -> None:
    message = parsed_email()
    service = build_service(config, [message])
    first = service.process_message("msg-1")
    writes_after_first = service.pb.writes
    second = service.process_message("msg-1")
    assert second.skipped is True
    assert second.status == "persisted"
    assert service.pb.writes == writes_after_first
    assert len(service.pb.collections["archivist_emails"]) == 1
    assert len(service.pb.collections["archivist_attention_items"]) == first.attention


def test_llm_failure_falls_back_to_heuristics(config) -> None:
    message = parsed_email(
        subject="Security alert",
        sender="no-reply@accounts.example.com",
        body="Suspicious login detected. Reset your password immediately.",
    )
    service = build_service(config, [message], llm=FakeLLM(error=LLMUnavailable("down")))
    result = service.process_message("msg-1")
    assert result.status == "persisted"
    assert result.classification is not None
    assert result.classification.provider == "heuristic"
    assert result.classification.primary_category == "account_security"
    assert result.attention >= 1
    assert result.llm_failure is True
    record = service.pb.get_email("msg-1")
    assert record["classification_provider"] == "heuristic"
    assert record["last_error"] == ""


def test_pocketbase_failure_preserves_archive_and_writes_outbox(config) -> None:
    message = parsed_email()
    pb = FakePocketBase()
    pb.fail_create = True
    service = build_service(config, [message], pb=pb)
    with pytest.raises(ProcessingError):
        service.process_message("msg-1")
    assert not pb.collections["archivist_emails"]
    assert config.outbox_dir.exists()
    assert (config.outbox_dir / "msg-1.json").exists()
    archived = list((config.archive_dir).glob("*/*/msg-1/body.txt"))
    assert archived


def test_outbox_replay_recovers_after_pocketbase_recovers(config) -> None:
    message = parsed_email()
    pb = FakePocketBase()
    pb.fail_create = True
    service = build_service(config, [message], pb=pb)
    first = service.sync(limit=None)
    assert first.failed == 1
    assert (config.outbox_dir / "msg-1.json").exists()

    pb.fail_create = False
    second = service.sync(limit=None)
    assert second.failed == 0
    assert pb.get_email("msg-1") is not None
    assert not (config.outbox_dir / "msg-1.json").exists()


def test_retry_limit_is_enforced(config) -> None:
    message = parsed_email("msg-1")
    pb = FakePocketBase()
    pb.create_record(
        "archivist_emails",
        {
            "gmail_message_id": "msg-1",
            "processing_status": "failed",
            "processing_attempts": 3,
        },
    )
    service = build_service(config, [message], pb=pb)
    result = service.process_message("msg-1")
    assert result.skipped is True
    assert "retry limit" in result.error


def test_retryable_failed_record_is_reprocessed(config) -> None:
    message = parsed_email("msg-1")
    pb = FakePocketBase()
    pb.create_record(
        "archivist_emails",
        {
            "gmail_message_id": "msg-1",
            "processing_status": "failed",
            "processing_attempts": 1,
        },
    )
    service = build_service(config, [message], pb=pb)
    result = service.process_message("msg-1")
    assert result.status == "persisted"
    assert pb.get_email("msg-1")["processing_status"] == "persisted"


def test_dry_run_performs_no_writes(config) -> None:
    message = parsed_email()
    service = build_service(config, [message])
    stats = service.sync(limit=1, dry_run=True)
    assert stats.processed == 1
    assert service.pb.writes == 0
    assert service.pb.collections["archivist_emails"] == []
    assert not list(config.archive_dir.glob("*/*/*"))


def test_backfill_offset_resumes_without_skipping(config) -> None:
    first = parsed_email("msg-a")
    second = parsed_email("msg-b", body="different body")
    gmail = FakeGmail([first, second])
    gmail.pages = [["msg-a", "msg-b"]]
    pb = FakePocketBase()
    service = ArchivistService(config, gmail=gmail, pocketbase=pb, llm=FakeLLM())

    first_run = service.sync(limit=1)
    assert first_run.processed == 1
    assert pb.get_email("msg-a") is not None
    assert pb.get_email("msg-b") is None
    state = pb.get_sync_state("user@example.org")
    assert state["initial_sync_complete"] is False
    assert state["backfill_offset"] == 1

    second_run = service.sync(limit=1)
    assert second_run.processed == 1
    assert pb.get_email("msg-b") is not None
    state = pb.get_sync_state("user@example.org")
    assert state["initial_sync_complete"] is True

    third_run = service.sync(limit=1)
    assert third_run.discovered == 0


def test_incremental_history_fetches_new_arrivals(config) -> None:
    first = parsed_email("msg-a")
    gmail = FakeGmail([first])
    gmail.pages = [["msg-a"]]
    pb = FakePocketBase()
    service = ArchivistService(config, gmail=gmail, pocketbase=pb, llm=FakeLLM())
    service.sync(limit=None)
    assert pb.get_sync_state("user@example.org")["initial_sync_complete"] is True

    arrival = parsed_email("msg-b", body="A brand new message", subject="New arrival")
    gmail.messages["msg-b"] = arrival
    gmail.history_ids = ["msg-b"]
    gmail.history_head = "101"
    service.llm = FakeLLM(
        make_classification(
            category="personal_important",
            importance="medium",
            requires_action=False,
            confidence=0.8,
        )
    )
    stats = service.sync(limit=None)
    assert stats.discovered == 1
    assert pb.get_email("msg-b") is not None
    assert pb.get_sync_state("user@example.org")["last_history_id"] == "101"


def test_expired_history_triggers_safe_rescan_without_duplicates(config) -> None:
    first = parsed_email("msg-a")
    gmail = FakeGmail([first])
    gmail.pages = [["msg-a"]]
    pb = FakePocketBase()
    service = ArchivistService(config, gmail=gmail, pocketbase=pb, llm=FakeLLM())
    service.sync(limit=None)

    gmail.history_expired = True
    stats = service.sync(limit=None)
    assert stats.discovered == 1
    assert stats.skipped == 1
    assert len(pb.collections["archivist_emails"]) == 1


def test_concurrent_sync_is_rejected(config) -> None:
    service = build_service(config, [parsed_email()])
    with sync_lock(config.state_dir / "sync.lock"), pytest.raises(SyncLocked):
        service.sync(limit=1)


def test_interrupted_fetched_record_recovers(config) -> None:
    message = parsed_email()
    pb = FakePocketBase()
    pb.create_record(
        "archivist_emails",
        {
            "gmail_message_id": "msg-1",
            "processing_status": "fetched",
            "processing_attempts": 1,
        },
    )
    service = build_service(config, [message], pb=pb)
    result = service.process_message("msg-1")
    assert result.status == "persisted"
    assert len(pb.collections["archivist_emails"]) == 1


def test_review_approval_reconstructs_classification_and_creates_attention(config) -> None:
    message = parsed_email()
    pb = FakePocketBase()
    llm = FakeLLM(
        make_classification(
            category="uncertain",
            confidence=0.3,
            importance="high",
            action_items=[ActionItem(description="Confirm the request")],
        )
    )
    service = build_service(config, [message], llm=llm, pb=pb)
    service.process_message("msg-1")
    record = pb.get_email("msg-1")
    assert record["needs_review"] is True
    assert pb.collections["archivist_attention_items"] == []

    reconstructed = classification_from_record(record)
    assert reconstructed.primary_category == "uncertain"
    assert reconstructed.action_items[0].description == "Confirm the request"
    reconstructed.needs_review = False
    drafts = plan_attention_items(
        reconstructed, "msg-1", source="human", include_review_pending=True
    )
    assert drafts
    created = service._persist_attention(record["id"], "msg-1", drafts, reconstructed)
    assert created == len(drafts)
    assert pb.collections["archivist_attention_items"]


def test_reprocessing_preserves_human_attention_status(config) -> None:
    message = parsed_email()
    pb = FakePocketBase()
    service = build_service(config, [message], pb=pb)
    service.process_message("msg-1")
    item = pb.collections["archivist_attention_items"][0]
    pb.update_record("archivist_attention_items", item["id"], {"status": "done"})

    service.llm = FakeLLM(
        make_classification(
            category="action_required",
            importance="high",
            action_items=[ActionItem(description="Completely reworded action")],
        )
    )
    service.process_message("msg-1", force=True)
    items = pb.collections["archivist_attention_items"]
    assert len(items) == 1
    assert items[0]["id"] == item["id"]
    assert items[0]["status"] == "done"
    assert "reworded" in items[0]["title"]


def test_reprocess_reclassifies_persisted_records(config) -> None:
    message = parsed_email()
    pb = FakePocketBase()
    first_llm = FakeLLM(make_classification(category="informational", importance="low", confidence=0.8))
    service = build_service(config, [message], llm=first_llm, pb=pb)
    assert service.process_message("msg-1").status == "persisted"
    assert pb.get_email("msg-1")["primary_category"] == "informational"

    service.llm = FakeLLM(
        make_classification(
            category="action_required",
            importance="high",
            confidence=0.9,
            action_items=[ActionItem(description="Do the thing")],
        )
    )
    stats = service.sync(reprocess=True, limit=10)
    assert stats.processed == 1
    assert pb.get_email("msg-1")["primary_category"] == "action_required"
    assert pb.collections["archivist_attention_items"]


def test_unhealthy_pocketbase_aborts_sync_before_processing(config) -> None:
    pb = FakePocketBase(healthy=False)
    service = build_service(config, [parsed_email()], pb=pb)
    with pytest.raises(PocketBaseError):
        service.sync(limit=1)
    assert pb.writes == 0
