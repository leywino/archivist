from __future__ import annotations

import os
from dataclasses import replace

import pytest

from archivist.config import Config
from archivist.errors import LLMUnavailable
from archivist.heuristics import classify_heuristic
from archivist.llm import LLMClient
from archivist.models import ParsedEmail

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("ARCHIVIST_RUN_INTEGRATION") != "1",
        reason="set ARCHIVIST_RUN_INTEGRATION=1 to touch real services",
    ),
]


def probe_email() -> ParsedEmail:
    return ParsedEmail(
        gmail_message_id="integration-probe",
        gmail_thread_id="integration-probe",
        subject="Invoice INV-9 payment due 2026-12-20",
        sender="billing@example.org",
        sender_name="Billing",
        recipients=["user@example.org"],
        body_text="Your invoice INV-9 for 42.50 USD is due on 2026-12-20. Please pay.",
        snippet="Invoice due",
    )


def test_configured_model_returns_valid_structured_output() -> None:
    config = Config.load()
    result = LLMClient(config).check()
    assert result["reachable"] is True
    assert result["auth_ok"] is True
    assert result["structured_output"] is True
    classification = LLMClient(config).classify(probe_email())
    assert classification.primary_category in {
        "financial",
        "deadline",
        "action_required",
        "education",
        "uncertain",
    }
    assert 0.0 <= classification.confidence <= 1.0


def test_unreachable_endpoint_falls_back_deterministically() -> None:
    config = Config.load()
    broken = replace(
        config,
        llm_base_url="http://127.0.0.1:9",
        llm_connect_timeout=0.5,
        llm_request_timeout=1.0,
        llm_max_attempts=1,
    )
    with pytest.raises(LLMUnavailable):
        LLMClient(broken).classify(probe_email())
    fallback = classify_heuristic(probe_email(), reason="integration test")
    assert fallback.primary_category == "financial"
    assert fallback.confidence < 0.9
