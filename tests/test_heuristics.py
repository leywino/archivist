from __future__ import annotations

from datetime import date

from archivist.heuristics import (
    classify_heuristic,
    find_action_items,
    find_amounts,
    find_deadlines,
)
from tests.conftest import parsed_email


def test_payment_due_email_is_high_and_obligated() -> None:
    parsed = parsed_email(
        subject="Tuition invoice INV-2026-88 due 20 December 2026",
        sender="bursar@example.edu",
        body=(
            "Your tuition invoice INV-2026-88 for 1,250.00 USD is due on "
            "20 December 2026. Please pay before the due date."
        ),
    )
    classification = classify_heuristic(parsed)
    assert classification.primary_category == "education"
    assert classification.importance == "high"
    assert classification.requires_action is True
    assert classification.financial_details
    assert classification.financial_details[0].amount == 1250.0
    assert classification.financial_details[0].currency == "USD"
    assert classification.financial_details[0].obligation is True
    assert classification.deadlines[0].date_iso == date(2026, 12, 20)


def test_security_fraud_email_is_critical() -> None:
    parsed = parsed_email(
        subject="Security alert",
        sender="no-reply@accounts.example.com",
        body="We detected unauthorized access and a suspicious login. Secure your account now.",
    )
    classification = classify_heuristic(parsed)
    assert classification.primary_category == "account_security"
    assert classification.importance == "critical"
    assert classification.requires_attention is True
    assert classification.action_items


def test_forwarding_confirmation_is_account_security() -> None:
    parsed = parsed_email(
        subject="(Gmail Forwarding Confirmation - Receive Mail from someone@example.org",
        sender="forwarding-noreply@google.com",
        body="Someone requested to forward mail to your account. Confirm or cancel this request.",
    )
    classification = classify_heuristic(parsed)
    assert classification.primary_category == "account_security"
    assert classification.importance == "high"
    assert classification.requires_attention is True


def test_newsletter_is_noise_with_no_action() -> None:
    parsed = parsed_email(
        subject="This week's newsletter: issue #42, huge sale",
        sender="news@example.com",
        body="Shop now for 50% off. Unsubscribe at any time.",
        headers={"List-Unsubscribe": "<https://example.com/u>", "Precedence": "bulk"},
    )
    classification = classify_heuristic(parsed)
    assert classification.primary_category in {"newsletter", "marketing"}
    assert classification.importance == "none"
    assert classification.requires_attention is False
    assert classification.requires_action is False


def test_legal_notice_requires_action_when_response_is_requested() -> None:
    parsed = parsed_email(
        subject="Legal notice from the court",
        sender="court@example.gov",
        body="You must respond to this legal notice before 2026-12-20.",
    )
    classification = classify_heuristic(parsed)
    assert classification.primary_category == "legal"
    assert classification.importance in {"high", "medium"}
    assert classification.requires_action is True


def test_pure_deadline_email_is_actionable() -> None:
    parsed = parsed_email(
        subject="Application deadline",
        sender="hr@example.org",
        body="Please submit the application no later than 2026-12-20.",
    )
    classification = classify_heuristic(parsed)
    assert classification.primary_category in {"deadline", "employment"}
    assert classification.importance == "high"
    assert classification.requires_action is True
    assert classification.deadlines[0].date_iso == date(2026, 12, 20)


def test_unmatched_message_is_uncertain_and_low_confidence() -> None:
    parsed = parsed_email(
        subject="Update",
        sender="notifications@example.com",
        body="ok",
    )
    classification = classify_heuristic(parsed)
    assert classification.primary_category == "uncertain"
    assert classification.confidence < 0.55
    classification.finalize(
        provider="heuristic",
        model="rules-v1",
        version="test",
        review_threshold=0.55,
        subject=parsed.subject,
    )
    assert classification.needs_review is True


def test_deadline_extraction_handles_iso_and_spelled_dates() -> None:
    iso = parsed_email(body="Registration closes 2026-01-31. Please complete it.")
    deadlines = find_deadlines(iso)
    assert deadlines and deadlines[0].date_iso == date(2026, 1, 31)

    spelled = parsed_email(body="Payment deadline: 5 February 2027. Please pay.")
    deadlines = find_deadlines(spelled)
    assert deadlines and deadlines[0].date_iso == date(2027, 2, 5)
    assert deadlines[0].date_text == "5 February 2027"


def test_ambiguous_dates_are_flagged() -> None:
    parsed = parsed_email(body="The deadline is 05/06/2026. Please respond.")
    deadlines = find_deadlines(parsed)
    assert deadlines and deadlines[0].ambiguous is True


def test_amount_extraction_requires_currency() -> None:
    assert find_amounts("You owe $42.50 now") == [(42.5, "USD", "$42.50")]
    assert find_amounts("You owe 42.50 now") == []


def test_action_items_do_not_invent_when_no_instruction() -> None:
    parsed = parsed_email(body="This is just a friendly note with no request.")
    assert find_action_items(parsed.body_text, []) == []
