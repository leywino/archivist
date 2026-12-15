"""Shared fixtures and in-memory fakes for tests."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from archivist.config import Config
from archivist.errors import GmailError, PocketBaseError
from archivist.gmail import MessagePage
from archivist.models import (
    Classification,
    ParsedEmail,
)
from archivist.pocketbase import (
    ATTENTION,
    EMAILS,
    LOG,
    SYNC_STATE,
)

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    env = {
        "PB_URL": "http://127.0.0.1:8090",
        "PB_AUTH_EMAIL": "admin@example.org",
        "PB_PASSWORD": "test-password",
        "LLM_VPS_URL": "http://127.0.0.1:9999",
        "FREELLMAPI_API_KEY": "test-key",
        "ARCHIVIST_DATA_DIR": str(tmp_path / "data"),
        "ARCHIVIST_ARCHIVE_DIR": str(tmp_path / "data" / "archive"),
        "ARCHIVIST_BODY_STORE_CHARS": "4000",
        "ARCHIVIST_LLM_ENABLED": "true",
        "ARCHIVIST_REVIEW_CONFIDENCE": "0.55",
        "ARCHIVIST_MAX_PROCESSING_ATTEMPTS": "3",
        "ARCHIVIST_LOG_LEVEL": "WARNING",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for key in ("PB_SERVICE_EMAIL", "PB_SERVICE_PASSWORD", "GMAIL_SCOPES"):
        monkeypatch.delenv(key, raising=False)
    cfg = Config.load(env=env)
    cfg.ensure_directories()
    return cfg


def parsed_email(
    message_id: str = "msg-1",
    *,
    subject: str = "Test subject",
    sender: str = "sender@example.org",
    sender_name: str = "Sender",
    body: str = "This is a test email body with enough content to be realistic.",
    snippet: str = "test email",
    date_value: datetime | None = None,
    attachments: list | None = None,
    headers: dict[str, str] | None = None,
    thread_id: str = "thread-1",
    body_html: str = "",
) -> ParsedEmail:
    return ParsedEmail(
        gmail_message_id=message_id,
        gmail_thread_id=thread_id,
        label_ids=["INBOX"],
        internal_date=date_value or datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc),
        snippet=snippet,
        subject=subject,
        sender=sender,
        sender_name=sender_name,
        recipients=["user@example.org"],
        date=date_value or datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc),
        body_text=body,
        body_html=body_html,
        headers=headers or {},
        attachments=attachments or [],
    )


def make_classification(
    *,
    category: str = "action_required",
    importance: str = "high",
    confidence: float = 0.9,
    requires_action: bool = True,
    requires_attention: bool = True,
    needs_review: bool | None = None,
    **kwargs: Any,
) -> Classification:
    payload = {
        "primary_category": category,
        "tags": kwargs.pop("tags", []),
        "importance": importance,
        "requires_attention": requires_attention,
        "requires_action": requires_action,
        "confidence": confidence,
        "summary": kwargs.pop("summary", "Test summary"),
        "reasoning": kwargs.pop("reasoning", "Test reasoning"),
        "action_items": kwargs.pop("action_items", []),
        "deadlines": kwargs.pop("deadlines", []),
        "financial_details": kwargs.pop("financial_details", []),
        "people": kwargs.pop("people", []),
        "organizations": kwargs.pop("organizations", []),
        "reference_numbers": kwargs.pop("reference_numbers", []),
        "suggested_follow_up": kwargs.pop("suggested_follow_up", None),
    }
    classification = Classification(**payload, **kwargs)
    classification.finalize(
        provider="llm",
        model="fake-model",
        version="test",
        review_threshold=0.55,
        subject="Test subject",
    )
    if needs_review is not None:
        classification.needs_review = needs_review
    return classification


class FakeGmail:
    def __init__(self, messages: list[ParsedEmail] | None = None):
        self.messages = {m.gmail_message_id: m for m in messages or []}
        self.pages: list[list[str]] | None = None
        self.history_ids: list[str] = []
        self.history_head: str = "100"
        self.history_expired = False
        self.profile_error: Exception | None = None

    def profile(self) -> dict[str, Any]:
        if self.profile_error:
            raise self.profile_error
        return {
            "emailAddress": "user@example.org",
            "messagesTotal": len(self.messages),
            "historyId": self.history_head,
        }

    def fetch_message(self, message_id: str) -> ParsedEmail:
        if message_id not in self.messages:
            raise GmailError(f"message {message_id} not found")
        return self.messages[message_id]

    def list_ids_page(self, query: str = "", *, page_token: str | None = None, page_size: int = 100) -> MessagePage:
        pages = self.pages or [list(self.messages)]
        index = int(page_token) if page_token else 0
        if index >= len(pages):
            return MessagePage([], None)
        next_token = str(index + 1) if index + 1 < len(pages) else None
        return MessagePage(list(pages[index]), next_token)

    def history_since(self, start_history_id: str):
        if self.history_expired:
            return [], None, True
        return list(self.history_ids), self.history_head, False

    def download_attachment(self, message_id: str, attachment_id: str) -> bytes:
        return b"attachment-bytes"


class FakePocketBase:
    def __init__(self, *, healthy: bool = True):
        self.healthy = healthy
        self.collections: dict[str, list[dict[str, Any]]] = {
            EMAILS: [],
            LOG: [],
            SYNC_STATE: [],
            ATTENTION: [],
        }
        self.writes = 0
        self._counter = 0
        self.fail_create = False
        self.fail_update = False

    # collections ---------------------------------------------------------
    def health(self) -> bool:
        return self.healthy

    def get_collection(self, name: str) -> dict[str, Any] | None:
        return {"id": f"col-{name}"} if name in self.collections else None

    # records -------------------------------------------------------------
    def _new_id(self) -> str:
        self._counter += 1
        return f"rec{self._counter:04d}"

    def create_record(self, collection: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.fail_create:
            raise PocketBaseError("simulated create failure")
        if collection == ATTENTION:
            key = payload.get("item_key")
            if any(item.get("item_key") == key for item in self.collections[ATTENTION]):
                raise PocketBaseError("duplicate item_key")
        if collection == EMAILS and any(
            item.get("gmail_message_id") == payload.get("gmail_message_id")
            for item in self.collections[EMAILS]
        ):
            raise PocketBaseError("duplicate gmail_message_id")
        record = {
            "id": self._new_id(),
            "created": datetime.now(timezone.utc).isoformat(),
            **payload,
        }
        self.collections[collection].append(record)
        self.writes += 1
        return dict(record)

    def update_record(self, collection: str, record_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.fail_update:
            raise PocketBaseError("simulated update failure")
        for record in self.collections[collection]:
            if record["id"] == record_id:
                record.update(payload)
                record["updated"] = datetime.now(timezone.utc).isoformat()
                self.writes += 1
                return dict(record)
        raise PocketBaseError(f"record {record_id} not found")

    def delete_record(self, collection: str, record_id: str) -> None:
        self.collections[collection] = [
            record for record in self.collections[collection] if record["id"] != record_id
        ]
        self.writes += 1

    def list_records(self, collection: str, **kwargs: Any) -> dict[str, Any]:
        items = list(self.collections.get(collection, []))
        return {"items": items, "totalItems": len(items), "page": 1, "totalPages": 1}

    def first_record(self, collection: str, filter: str = "", sort: str = "") -> dict[str, Any] | None:
        if collection == EMAILS and filter.startswith("gmail_message_id="):
            wanted = filter.split("=", 1)[1].strip('"')
            for record in self.collections[EMAILS]:
                if record.get("gmail_message_id") == wanted:
                    return record
        if collection == ATTENTION and filter.startswith("item_key="):
            wanted = filter.split("=", 1)[1].strip('"')
            for record in self.collections[ATTENTION]:
                if record.get("item_key") == wanted:
                    return record
        if collection == SYNC_STATE and filter.startswith("account_email="):
            wanted = filter.split("=", 1)[1].strip('"')
            for record in self.collections[SYNC_STATE]:
                if record.get("account_email") == wanted:
                    return record
        return None

    def get_email(self, message_id: str) -> dict[str, Any] | None:
        return self.first_record(EMAILS, f'gmail_message_id="{message_id}"')

    def find_email_by_body_hash(self, body_hash: str, exclude_id: str = "") -> dict[str, Any] | None:
        for record in self.collections[EMAILS]:
            if record.get("body_hash") == body_hash and record.get("gmail_message_id") != exclude_id:
                return record
        return None

    def upsert_email(self, payload: dict[str, Any], existing_id: str | None = None) -> dict[str, Any]:
        if existing_id:
            return self.update_record(EMAILS, existing_id, payload)
        return self.create_record(EMAILS, payload)

    def find_attention_item(self, item_key: str) -> dict[str, Any] | None:
        return self.first_record(ATTENTION, f'item_key="{item_key}"')

    def list_attention_for_email(self, email_id: str) -> list[dict[str, Any]]:
        return [
            item for item in self.collections[ATTENTION] if item.get("email") == email_id
        ]

    def get_sync_state(self, account_email: str) -> dict[str, Any] | None:
        return self.first_record(SYNC_STATE, f'account_email="{account_email}"')

    def upsert_sync_state(self, account_email: str, payload: dict[str, Any]) -> dict[str, Any]:
        existing = self.get_sync_state(account_email)
        if existing:
            return self.update_record(SYNC_STATE, existing["id"], payload)
        return self.create_record(SYNC_STATE, {**payload, "account_email": account_email})

    def log_event(self, payload: dict[str, Any]) -> None:
        self.create_record(LOG, payload)


class FakeLLM:
    def __init__(self, classification: Classification | None = None, error: Exception | None = None):
        self.classification = classification or make_classification()
        self.error = error
        self.calls = 0
        self.model_used = "fake-model"

    def classify(self, parsed: ParsedEmail) -> Classification:
        self.calls += 1
        if self.error:
            raise self.error
        return self.classification.model_copy(deep=True)
