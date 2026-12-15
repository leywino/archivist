from __future__ import annotations

import os

import pytest

from archivist.config import Config
from archivist.gmail import GmailClient

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("ARCHIVIST_RUN_INTEGRATION") != "1",
        reason="set ARCHIVIST_RUN_INTEGRATION=1 to touch real services",
    ),
]


def test_profile_authentication() -> None:
    config = Config.load()
    gmail = GmailClient(config)
    profile = gmail.profile()
    assert profile.get("emailAddress")
    assert int(profile.get("messagesTotal", 0)) >= 0
    assert config.gmail_scopes == ("https://www.googleapis.com/auth/gmail.readonly",)


def test_list_and_fetch_real_message() -> None:
    config = Config.load()
    gmail = GmailClient(config)
    ids = list(gmail.list_message_ids(limit=5))
    assert ids, "expected at least one inbox message"
    parsed = gmail.fetch_message(ids[0])
    assert parsed.gmail_message_id == ids[0]
    assert parsed.gmail_thread_id
    assert parsed.body_text or parsed.body_html or parsed.snippet
    assert parsed.date is not None
    assert parsed.sender


def test_pagination_returns_a_token_when_more_messages_exist() -> None:
    config = Config.load()
    gmail = GmailClient(config)
    page = gmail.list_ids_page(query="in:inbox", page_size=2)
    assert len(page.message_ids) <= 2
    if page.next_page_token:
        second = gmail.list_ids_page(query="in:inbox", page_token=page.next_page_token, page_size=2)
        assert set(page.message_ids).isdisjoint(second.message_ids)
