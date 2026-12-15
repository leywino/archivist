from __future__ import annotations

import os
import secrets
import time
from dataclasses import replace
from datetime import date

import pytest

from archivist.config import Config
from archivist.errors import PocketBaseError
from archivist.pipeline import ArchivistService
from archivist.pocketbase import (
    ATTENTION,
    EMAILS,
    SERVICE_COLLECTION,
    SYNC_STATE,
    PocketBaseClient,
    collection_summary,
    to_pb_date,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("ARCHIVIST_RUN_INTEGRATION") != "1",
        reason="set ARCHIVIST_RUN_INTEGRATION=1 to touch real services",
    ),
]

MARKER = f"__archivist_test__{int(time.time())}"


@pytest.fixture(scope="module")
def pb() -> PocketBaseClient:
    client = PocketBaseClient(Config.load())
    assert client.health()
    client.login(force=True)
    assert client.is_superuser
    return client


def test_provisioning_is_idempotent_and_preserves_other_collections(pb: PocketBaseClient) -> None:
    before = {collection["name"] for collection in pb.list_collections()}
    report = pb.ensure_collections()
    assert not report["created"]
    after = {collection["name"] for collection in pb.list_collections()}
    assert before == after
    summary = collection_summary(pb)
    assert all(info["exists"] for info in summary.values())


def test_required_schema_fields_exist(pb: PocketBaseClient) -> None:
    emails = pb.get_collection(EMAILS)
    assert emails is not None
    names = {field["name"] for field in pb.collection_fields(emails)}
    for required in (
        "gmail_message_id",
        "body_hash",
        "processing_status",
        "needs_review",
        "classification_provider",
        "classification_version",
        "validation_warnings",
        "needs_review",
        "review_notes",
    ):
        assert required in names
    sync = pb.get_collection(SYNC_STATE)
    assert sync is not None
    assert "initial_sync_complete" in {field["name"] for field in pb.collection_fields(sync)}


def test_crud_self_test_uses_only_its_own_marker(pb: PocketBaseClient) -> None:
    created = pb.create_record(
        SYNC_STATE,
        {"account_email": MARKER, "sync_status": "selftest", "messages_processed": 0},
    )
    try:
        fetched = pb.first_record(SYNC_STATE, f"account_email={pb.quote(MARKER)}")
        assert fetched and fetched["id"] == created["id"]
        pb.update_record(SYNC_STATE, created["id"], {"messages_processed": 7})
        updated = pb.first_record(SYNC_STATE, f"account_email={pb.quote(MARKER)}")
        assert int(updated["messages_processed"]) == 7
    finally:
        pb.delete_record(SYNC_STATE, created["id"])
    assert pb.first_record(SYNC_STATE, f"account_email={pb.quote(MARKER)}") is None


def test_unique_message_id_constraint(pb: PocketBaseClient) -> None:
    payload = {
        "gmail_message_id": MARKER,
        "body_hash": "testhash",
        "processing_status": "test",
        "subject": "integration test record",
    }
    first = pb.create_record(EMAILS, payload)
    try:
        with pytest.raises(PocketBaseError):
            pb.create_record(EMAILS, payload)
    finally:
        pb.delete_record(EMAILS, first["id"])
    assert pb.get_email(MARKER) is None


def test_attention_relation_and_date_field(pb: PocketBaseClient) -> None:
    email = pb.create_record(
        EMAILS,
        {
            "gmail_message_id": MARKER,
            "body_hash": "attentionhash",
            "processing_status": "test",
        },
    )
    try:
        item = pb.create_record(
            ATTENTION,
            {
                "email": email["id"],
                "gmail_message_id": MARKER,
                "item_key": MARKER,
                "kind": "deadline",
                "title": "Test deadline",
                "status": "open",
                "source": "test",
                "due_date": to_pb_date(date(2026, 12, 20)),
            },
        )
        assert item["due_date"].startswith("2026-12-20")
        related = pb.list_attention_for_email(email["id"])
        assert len(related) == 1
    finally:
        pb.delete_record(EMAILS, email["id"])
    assert pb.list_attention_for_email(email["id"]) == []


def test_service_account_can_authenticate_with_least_privilege(pb: PocketBaseClient) -> None:
    email = f"archivist-selftest-{int(time.time())}@example.org"
    password = secrets.token_urlsafe(24)
    runtime_config = replace(
        Config.load(),
        pocketbase_service_email=email,
        pocketbase_service_password=password,
    )
    runtime = PocketBaseClient(runtime_config)
    try:
        result = runtime.ensure_service_account()
        assert result["email"] == email
        authenticated = PocketBaseClient(runtime_config)
        authenticated.login()
        assert authenticated.is_superuser is False
        assert authenticated._auth_collection == SERVICE_COLLECTION
        for name in (EMAILS, ATTENTION, SYNC_STATE, "archivist_processing_log"):
            assert authenticated.collection_record_access(name) == "ok"
        ArchivistService(
            runtime_config,
            gmail=object(),
            pocketbase=authenticated,
            llm=object(),
        ).verify_collections()
    finally:
        pb.login(force=True, superuser=True)
        # Auth records are not in a base collection, so query the endpoint directly.
        response = pb.request(
            "GET",
            f"collections/{SERVICE_COLLECTION}/records",
            params={"filter": f'email={pb.quote(email)}', "perPage": 1},
        ).json()
        for item in response.get("items", []):
            pb.request("DELETE", f"collections/{SERVICE_COLLECTION}/records/{item['id']}")
