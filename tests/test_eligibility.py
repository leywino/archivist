from __future__ import annotations

import json
from pathlib import Path

import pytest

from archivist.config import Config
from archivist.eligibility import (
    ARCHIVE_ONLY,
    ATTENTION_ELIGIBLE,
    REVIEW_REQUIRED,
    EligibilityRules,
    evaluate_eligibility,
)
from archivist.errors import LLMUnavailable
from tests.conftest import (
    FakeGmail,
    FakeLLM,
    FakePocketBase,
    make_classification,
    parsed_email,
)


def evaluate(message, rules=None):
    return evaluate_eligibility(message, rules or EligibilityRules())


def github_message(
    subject: str,
    body: str,
    *,
    headers: dict[str, str] | None = None,
    message_id: str = "gh-1",
):
    base = {
        "From": "GitHub <notifications@github.com>",
        "List-Id": "owner/repo <owner.repo.github.com>",
    }
    base.update(headers or {})
    return parsed_email(
        message_id,
        subject=subject,
        sender="notifications@github.com",
        sender_name="GitHub",
        body=body,
        headers=base,
    )


# ── human correspondence ─────────────────────────────────────────────────────


def test_personal_gmail_message_is_eligible() -> None:
    message = parsed_email(
        subject="Dinner on Saturday?",
        sender="alice.friend@gmail.com",
        sender_name="Alice",
        body="Hi, are you free for dinner on Saturday? Let me know what you think.",
    )
    decision = evaluate(message)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "human_correspondence"


def test_company_employee_email_is_eligible() -> None:
    message = parsed_email(
        subject="Contract review",
        sender="jordan.lee@company.com",
        sender_name="Jordan Lee",
        body="Hi, I reviewed the contract and wanted to share my notes. Could you send the signed copy?",
    )
    decision = evaluate(message)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "human_correspondence"


def test_recruiter_email_is_eligible() -> None:
    message = parsed_email(
        subject="Opportunity at Acme",
        sender="recruiter@acme.com",
        sender_name="Talent Team",
        body="Hello, I'm a recruiter at Acme and I wanted to reach out about a role. Are you open to a call?",
    )
    decision = evaluate(message)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "human_correspondence"


def test_university_finance_correspondence_is_eligible() -> None:
    message = parsed_email(
        subject="Re: Your refund request",
        sender="finance.office@example.edu",
        sender_name="Finance Office",
        body="Dear Student,\n\nThanks for your message. We processed your refund request and attached the confirmation. Let me know if you need anything else.",
        headers={"In-Reply-To": "<refund-1@example.edu>"},
    )
    decision = evaluate(message)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "human_correspondence"


def test_customer_support_reply_is_eligible() -> None:
    message = parsed_email(
        subject="Re: Issue with my order",
        sender="support@vendor.com",
        sender_name="Sam from Support",
        body="Hi, sorry for the delay. I looked into your issue and fixed the problem. Let me know if it works now.",
        headers={"In-Reply-To": "<ticket-1@vendor.com>"},
    )
    decision = evaluate(message)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "human_correspondence"


def test_reply_in_existing_conversation_is_eligible() -> None:
    message = parsed_email(
        subject="Re: Project plan",
        sender="colleague@example.org",
        sender_name="Chris",
        body="Sounds good to me. I'll take the first draft.",
        headers={"References": "<plan-1@example.org>"},
    )
    decision = evaluate(message)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "human_correspondence"


# ── automated noise ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("subject", "sender", "body", "headers", "reason"),
    [
        (
            "Security alert",
            "no-reply@accounts.google.com",
            "We noticed a new sign-in to your Google Account from a familiar device. Review your recent activity.",
            {},
            "routine_google_security_notification",
        ),
        (
            "New sign-in on Chrome",
            "no-reply@accounts.google.com",
            "Your Google Account was used to sign in on a new device.",
            {},
            "routine_google_security_notification",
        ),
        (
            "Security alert",
            "no-reply@accounts.google.com",
            "You allowed personal-mode-app access to some of your Google Account. "
            "If you didn't allow this, review your account activity.",
            {},
            "routine_google_security_notification",
        ),
        (
            "(Gmail Forwarding Confirmation - Receive Mail from someone@example.org - someone@example.org)",
            "forwarding-noreply@google.com",
            "We have received a request to forward mail from someone@example.org. "
            "To confirm this request, click the link below.",
            {},
            "routine_google_security_notification",
        ),
        (
            "(Gmail Forwarding confirmation - Receive mail from another@example.org)",
            "forwarding-noreply@google.com",
            "We have received a request to forward mail from another@example.org. "
            "To confirm this request, click the link below.",
            {},
            "routine_google_security_notification",
        ),
        (
            "Your verification code",
            "no-reply@example.com",
            "Your verification code is 482913. Enter this code to continue.",
            {},
            "automated_otp",
        ),
        (
            "[owner/repo] Run succeeded: Tests - main (abc123)",
            "notifications@github.com",
            "GitHub Actions workflow run succeeded.",
            {"List-Id": "owner/repo <owner.repo.github.com>"},
            "github_actions_excluded",
        ),
        (
            "[owner/repo] Run failed: Tests - main (abc123)",
            "notifications@github.com",
            "GitHub Actions workflow run failed.",
            {"List-Id": "owner/repo <owner.repo.github.com>"},
            "github_actions_excluded",
        ),
        (
            "[owner/repo] Dependabot alert: bump lodash",
            "notifications@github.com",
            "Dependabot opened a pull request to update a dependency.",
            {"List-Id": "owner/repo <owner.repo.github.com>"},
            "github_dependabot_excluded",
        ),
        (
            "[owner/repo] You have a new star",
            "notifications@github.com",
            "alice starred your repository.",
            {"List-Id": "owner/repo <owner.repo.github.com>"},
            "github_vanity_excluded",
        ),
        (
            "This week's newsletter: issue #42, huge sale",
            "news@example.com",
            "Shop now for 50% off. Unsubscribe at any time.",
            {"List-Unsubscribe": "<https://example.com/u>", "Precedence": "bulk"},
            "automated_marketing",
        ),
        (
            "Limited time offer for you",
            "marketing@shop.example",
            "View this email in your browser. Shop now and save 30%.",
            {"List-Unsubscribe": "<https://shop.example/u>"},
            "automated_marketing",
        ),
        (
            "Thank you for applying to Acme",
            "no-reply@acme.com",
            "We have received your application. Application acknowledgement.",
            {},
            "automated_application_acknowledgement",
        ),
        (
            "Your transaction alert",
            "alerts@bank.example",
            "A transaction was made on your card. Payment was received from merchant.",
            {},
            "automated_transaction_notification",
        ),
        (
            "Order confirmation #12345",
            "orders@shop.example",
            "Thanks for your order. Your order has been confirmed.",
            {},
            "automated_order_confirmation",
        ),
        (
            "Shipping update for your package",
            "shipping@shop.example",
            "Your package is out for delivery. Tracking number: ABC123.",
            {},
            "automated_shipping_update",
        ),
    ],
)
def test_routine_automated_noise_is_archive_only(subject, sender, body, headers, reason) -> None:
    message = parsed_email(
        subject=subject, sender=sender, sender_name="Notifications", body=body, headers=headers
    )
    decision = evaluate(message)
    assert decision.decision == ARCHIVE_ONLY
    assert decision.reason == reason


def test_google_suspicious_activity_remains_eligible() -> None:
    message = parsed_email(
        subject="Security alert: suspicious sign-in",
        sender="no-reply@accounts.google.com",
        sender_name="Google",
        body="We detected suspicious sign-in activity on your Google Account. "
        "Someone accessed your account and your password was changed.",
    )
    decision = evaluate(message)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "consequential_security_incident"


def test_dependabot_sender_is_archive_only() -> None:
    message = parsed_email(
        subject="[owner/repo] Pull request opened: Bump lodash",
        sender="notifications@github.com",
        sender_name="dependabot[bot]",
        body="dependabot opened a pull request.",
        headers={
            "List-Id": "owner/repo <owner.repo.github.com>",
            "X-GitHub-Sender": "dependabot[bot]",
        },
    )
    decision = evaluate(message)
    assert decision.decision == ARCHIVE_ONLY
    assert decision.reason == "github_dependabot_excluded"


# ── GitHub collaboration ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("subject", "body", "headers", "reason"),
    [
        (
            "[owner/repo] Issue opened: Bug in parser (#42)",
            "alice opened an issue in owner/repo.",
            {},
            "github_issue",
        ),
        (
            "[owner/repo] Pull request opened: Fix parser (#43)",
            "alice opened a pull request in owner/repo.",
            {},
            "github_pull_request",
        ),
        (
            "[owner/repo] Review requested on pull request #43",
            "alice requested your review on pull request #43.",
            {"X-GitHub-Reason": "review_requested"},
            "github_review_request",
        ),
        (
            "[owner/repo] alice requested changes on pull request #43",
            "alice reviewed pull request #43 and requested changes.",
            {},
            "github_review",
        ),
        (
            "[owner/repo] alice commented on issue #42",
            "alice commented on issue #42.",
            {},
            "github_comment",
        ),
        (
            "[owner/repo] alice mentioned you in issue #42",
            "alice mentioned you in issue #42.",
            {"X-GitHub-Reason": "mention"},
            "github_mention",
        ),
        (
            "[owner/repo] New discussion: Architecture ideas",
            "alice started a discussion in owner/repo.",
            {},
            "github_discussion",
        ),
        (
            "[owner/repo] Invitation to collaborate",
            "alice invited you to collaborate on owner/repo.",
            {},
            "github_invitation",
        ),
    ],
)
def test_meaningful_github_events_are_eligible(subject, body, headers, reason) -> None:
    decision = evaluate(github_message(subject, body, headers=headers))
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == reason


def test_github_event_configuration_can_change_allow_and_deny() -> None:
    message = github_message(
        "[owner/repo] alice commented on issue #42",
        "alice commented on issue #42.",
    )
    rules = EligibilityRules(github_deny=("comment",), github_allow=("issue",))
    decision = evaluate(message, rules)
    assert decision.decision == ARCHIVE_ONLY
    assert decision.reason == "github_comment_excluded"


# ── consequential automation ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("subject", "sender", "body", "decision_reason"),
    [
        (
            "Payment failed for your subscription",
            "billing@service.example",
            "Your payment failed and your card was declined. Update your payment method.",
            "consequential_payment_failure",
        ),
        (
            "Domain expiration warning",
            "renewals@registrar.example",
            "Your domain example.org will expire in 7 days. Renew your domain now.",
            "domain_expiration_warning",
        ),
        (
            "SSL certificate expiration",
            "monitoring@host.example",
            "The SSL certificate for example.org expires in 3 days.",
            "ssl_expiration_warning",
        ),
        (
            "Your VPS is suspended",
            "billing@vps.example",
            "Your VPS instance has been suspended due to an overdue invoice.",
            "vps_suspension_warning",
        ),
        (
            "University fee deadline",
            "no-reply@portal.example.edu",
            "The university tuition fee deadline is 2026-12-20. You must pay by this date.",
            "consequential_university_deadline",
        ),
        (
            "Government notice: tax bill",
            "no-reply@tax.example.gov",
            "This is an official notice from the government. You must respond before 2026-12-20.",
            "consequential_government_notice",
        ),
        (
            "Please sign the attached document",
            "no-reply@docusign.example",
            "A document is ready for signature. Please sign the attached contract.",
            "document_signing_request",
        ),
        (
            "Security alert: password changed",
            "no-reply@accounts.example.com",
            "Someone accessed your account and your password was changed. Review this unauthorized login immediately.",
            "consequential_security_incident",
        ),
    ],
)
def test_consequential_automated_notices_are_eligible(
    subject, sender, body, decision_reason
) -> None:
    message = parsed_email(subject=subject, sender=sender, sender_name="Service", body=body)
    decision = evaluate(message)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == decision_reason


def test_routine_bank_email_is_not_treated_as_consequential() -> None:
    message = parsed_email(
        subject="Your monthly statement is available",
        sender="no-reply@bank.example",
        body="Your monthly account statement is now available online.",
    )
    decision = evaluate(message)
    assert decision.decision == ARCHIVE_ONLY
    assert decision.reason == "automated_bank_statement"


# ── edge cases ───────────────────────────────────────────────────────────────


def test_automated_looking_sender_with_genuine_personal_message_is_eligible() -> None:
    message = parsed_email(
        subject="Your application",
        sender="no-reply@company.com",
        sender_name="Maria",
        body=(
            "Hi, I wanted to personally reach out about your application. "
            "Let me know if you have any questions and I will help."
        ),
    )
    decision = evaluate(message)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "human_correspondence"
    assert decision.signals.get("automated_sender_overridden_by_content") is True


def test_company_domain_with_human_correspondence_is_eligible() -> None:
    message = parsed_email(
        subject="Quick question",
        sender="ana@company.com",
        sender_name="Ana",
        body="Hi, could you send me the latest numbers? Let me know when you have a moment.",
    )
    decision = evaluate(message)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "human_correspondence"


def test_unknown_sender_with_personal_message_is_eligible() -> None:
    message = parsed_email(
        subject="Hello from a new colleague",
        sender="new.person@unknown.example",
        sender_name="New Person",
        body="Hi, we met at the conference. I wanted to follow up and ask if you are free next week.",
    )
    decision = evaluate(message)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "human_correspondence"


def test_conflicting_signals_go_to_review() -> None:
    message = parsed_email(
        subject="Your account",
        sender="no-reply@service.example",
        body="Hi, please check your account.",
    )
    decision = evaluate(message)
    assert decision.decision == REVIEW_REQUIRED
    assert decision.reason == "uncertain_sender_type"


def test_user_inclusion_rule_overrides_generic_exclusion() -> None:
    message = parsed_email(
        subject="Weekly newsletter",
        sender="news@example.com",
        body="Shop now for 50% off. Unsubscribe at any time.",
        headers={"List-Unsubscribe": "<https://example.com/u>"},
    )
    rules = EligibilityRules(include_senders=("news@example.com",))
    decision = evaluate(message, rules)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "user_inclusion_rule"


def test_user_inclusion_domain_rule_overrides_generic_exclusion() -> None:
    message = parsed_email(
        subject="Security alert",
        sender="no-reply@accounts.google.com",
        body="New sign-in to your Google Account.",
    )
    rules = EligibilityRules(include_domains=("google.com",))
    decision = evaluate(message, rules)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "user_inclusion_rule"


def test_user_exclusion_rule_overrides_generic_inclusion() -> None:
    message = parsed_email(
        subject="Dinner?",
        sender="friend@example.org",
        body="Hi, are you free for dinner? Let me know.",
    )
    rules = EligibilityRules(exclude_senders=("friend@example.org",))
    decision = evaluate(message, rules)
    assert decision.decision == ARCHIVE_ONLY
    assert decision.reason == "user_exclusion_rule"


def test_user_exclusion_rule_does_not_hide_security_incident() -> None:
    message = parsed_email(
        subject="Security alert",
        sender="no-reply@accounts.example.com",
        body="Someone accessed your account and your password was changed.",
    )
    rules = EligibilityRules(exclude_domains=("example.com",))
    decision = evaluate(message, rules)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "consequential_security_incident"
    assert "user_exclusion_overridden" in decision.signals


def test_user_rules_from_config_file_override_heuristics(tmp_path: Path) -> None:
    rules_path = tmp_path / "eligibility.json"
    rules_path.write_text(
        json.dumps(
            {
                "exclude_senders": ["friend@example.org"],
                "rules": [
                    {
                        "action": "include",
                        "match": {"sender": "news@example.com"},
                        "reason": "allow_my_newsletter",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    rules = EligibilityRules.from_config(rules_path)
    friend = parsed_email(
        subject="Dinner?",
        sender="friend@example.org",
        body="Hi, are you free for dinner? Let me know.",
    )
    assert evaluate(friend, rules).decision == ARCHIVE_ONLY
    newsletter = parsed_email(
        subject="Weekly newsletter",
        sender="news@example.com",
        body="Shop now for 50% off. Unsubscribe.",
        headers={"List-Unsubscribe": "<https://example.com/u>"},
    )
    decision = evaluate(newsletter, rules)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "allow_my_newsletter"


def test_missing_headers_and_metadata_do_not_crash() -> None:
    message = parsed_email(
        subject="",
        sender="",
        sender_name="",
        body="",
        snippet="",
        headers={},
    )
    decision = evaluate(message)
    assert decision.decision == REVIEW_REQUIRED
    assert decision.reason == "uncertain_sender_type"


def test_malformed_sender_with_personal_content_goes_to_review() -> None:
    message = parsed_email(
        subject="Hello",
        sender="not-an-email-address",
        body="This is an update.",
        headers={},
    )
    decision = evaluate(message)
    assert decision.decision == REVIEW_REQUIRED


def test_missing_headers_but_personal_body_is_eligible() -> None:
    message = parsed_email(
        subject="",
        sender="alice@example.org",
        body="Hi, I wanted to ask if you are free tomorrow. Let me know.",
        headers={},
    )
    decision = evaluate(message)
    assert decision.decision == ATTENTION_ELIGIBLE
    assert decision.reason == "human_correspondence"


def test_eligibility_works_with_llm_unavailable(config) -> None:
    message = parsed_email(
        subject="Dinner?",
        sender="friend@example.org",
        body="Hi, are you free for dinner? Let me know.",
    )
    llm = FakeLLM(error=LLMUnavailable("down"))
    service = __import__("archivist.pipeline", fromlist=["ArchivistService"]).ArchivistService(
        config, gmail=FakeGmail([message]), pocketbase=FakePocketBase(), llm=llm
    )
    result = service.process_message("msg-1")
    assert result.eligibility_decision == ATTENTION_ELIGIBLE
    assert result.classification is not None
    assert result.classification.provider == "heuristic"
    assert result.llm_failure is True


# ── pipeline integration ─────────────────────────────────────────────────────


def test_archive_only_never_creates_attention_and_skips_llm(config) -> None:
    from archivist.pipeline import ArchivistService

    message = parsed_email(
        subject="Security alert",
        sender="no-reply@accounts.google.com",
        sender_name="Google",
        body="We noticed a new sign-in to your Google Account from a familiar device.",
    )
    pb = FakePocketBase()
    llm = FakeLLM(
        make_classification(
            category="account_security",
            importance="critical",
            requires_attention=True,
            requires_action=True,
        )
    )
    service = ArchivistService(config, gmail=FakeGmail([message]), pocketbase=pb, llm=llm)
    result = service.process_message("msg-1")
    assert result.status == "persisted"
    assert result.attention == 0
    assert result.eligibility_decision == ARCHIVE_ONLY
    assert result.eligibility_reason == "routine_google_security_notification"
    assert llm.calls == 0
    assert pb.collections["archivist_attention_items"] == []
    record = pb.get_email("msg-1")
    assert record["eligibility_decision"] == ARCHIVE_ONLY
    assert record["eligibility_reason"] == "routine_google_security_notification"
    assert record["importance"] == "none"
    events = [item for item in pb.collections["archivist_processing_log"]]
    eligibility_events = [item for item in events if item["event_type"] == "eligibility"]
    assert len(eligibility_events) == 1
    assert eligibility_events[0]["status"] == ARCHIVE_ONLY
    assert eligibility_events[0]["metadata"]["reason"] == "routine_google_security_notification"


def test_review_required_creates_no_attention_and_skips_llm(config) -> None:
    from archivist.pipeline import ArchivistService

    message = parsed_email(
        subject="Your account",
        sender="no-reply@service.example",
        body="Hi, please check your account.",
    )
    pb = FakePocketBase()
    llm = FakeLLM()
    service = ArchivistService(config, gmail=FakeGmail([message]), pocketbase=pb, llm=llm)
    result = service.process_message("msg-1")
    assert result.status == "needs_review"
    assert result.attention == 0
    assert result.eligibility_decision == REVIEW_REQUIRED
    assert llm.calls == 0
    assert pb.collections["archivist_attention_items"] == []
    record = pb.get_email("msg-1")
    assert record["needs_review"] is True
    assert record["processing_status"] == "needs_review"
    assert record["eligibility_decision"] == REVIEW_REQUIRED
    assert record["eligibility_reason"] == "uncertain_sender_type"


def test_attention_eligible_reaches_llm_and_creates_attention(config) -> None:
    from archivist.pipeline import ArchivistService

    message = parsed_email(
        subject="Dinner?",
        sender="friend@example.org",
        body="Hi, are you free for dinner? Let me know.",
    )
    pb = FakePocketBase()
    llm = FakeLLM(
        make_classification(
            category="personal_important",
            importance="medium",
            requires_action=True,
            action_items=[],
        )
    )
    service = ArchivistService(config, gmail=FakeGmail([message]), pocketbase=pb, llm=llm)
    result = service.process_message("msg-1")
    assert result.eligibility_decision == ATTENTION_ELIGIBLE
    assert result.eligibility_reason == "human_correspondence"
    assert llm.calls == 1
    assert pb.get_email("msg-1")["eligibility_decision"] == ATTENTION_ELIGIBLE


def test_routine_google_confirmations_create_no_attention(config) -> None:
    from archivist.pipeline import ArchivistService

    messages = [
        parsed_email(
            "msg-security-alert",
            subject="Security alert",
            sender="no-reply@accounts.google.com",
            sender_name="Google",
            body="You allowed personal-mode-app access to some of your Google Account. "
            "If you didn't allow this, review your account activity.",
        ),
        parsed_email(
            "msg-forwarding-1",
            subject="(Gmail Forwarding Confirmation - Receive Mail from user1@example.com)",
            sender="forwarding-noreply@google.com",
            sender_name="Gmail Team",
            body="We have received a request to forward mail from user1@example.com. "
            "To confirm this request, click the link below.",
        ),
        parsed_email(
            "msg-forwarding-2",
            subject="(Gmail Forwarding confirmation - Receive mail from user2@example.com)",
            sender="forwarding-noreply@google.com",
            sender_name="Gmail Team",
            body="We have received a request to forward mail from user2@example.com. "
            "To confirm this request, click the link below.",
        ),
    ]
    pb = FakePocketBase()
    llm = FakeLLM()
    service = ArchivistService(config, gmail=FakeGmail(messages), pocketbase=pb, llm=llm)
    for message in messages:
        result = service.process_message(message.gmail_message_id)
        assert result.status == "persisted"
        assert result.eligibility_decision == ARCHIVE_ONLY
        assert result.eligibility_reason == "routine_google_security_notification"
        assert result.attention == 0
    assert llm.calls == 0
    assert pb.collections["archivist_attention_items"] == []


def test_repeated_ingestion_of_archive_only_is_idempotent(config) -> None:
    from archivist.pipeline import ArchivistService

    message = parsed_email(
        subject="Weekly newsletter",
        sender="news@example.com",
        body="Shop now for 50% off. Unsubscribe.",
        headers={"List-Unsubscribe": "<https://example.com/u>"},
    )
    pb = FakePocketBase()
    llm = FakeLLM()
    service = ArchivistService(config, gmail=FakeGmail([message]), pocketbase=pb, llm=llm)
    first = service.process_message("msg-1")
    writes = pb.writes
    second = service.process_message("msg-1")
    assert first.status == "persisted"
    assert second.skipped is True
    assert pb.writes == writes
    assert llm.calls == 0
    assert len(pb.collections["archivist_emails"]) == 1
    assert pb.collections["archivist_attention_items"] == []


def test_archive_only_does_not_delete_existing_attention_items(config) -> None:
    from archivist.pipeline import ArchivistService

    message = parsed_email(
        subject="Weekly newsletter",
        sender="news@example.com",
        body="Shop now for 50% off. Unsubscribe.",
        headers={"List-Unsubscribe": "<https://example.com/u>"},
    )
    pb = FakePocketBase()
    record = pb.create_record(
        "archivist_emails",
        {
            "gmail_message_id": "msg-1",
            "processing_status": "persisted",
            "processing_attempts": 1,
        },
    )
    pb.create_record(
        "archivist_attention_items",
        {
            "email": record["id"],
            "gmail_message_id": "msg-1",
            "item_key": "existing-key",
            "kind": "information",
            "status": "open",
            "source": "classifier",
        },
    )
    service = ArchivistService(config, gmail=FakeGmail([message]), pocketbase=pb, llm=FakeLLM())
    result = service.process_message("msg-1", force=True)
    assert result.status == "persisted"
    assert result.eligibility_decision == ARCHIVE_ONLY
    assert len(pb.collections["archivist_attention_items"]) == 1
    assert pb.collections["archivist_attention_items"][0]["item_key"] == "existing-key"


def test_config_loads_eligibility_settings(tmp_path: Path) -> None:
    rules_path = tmp_path / "eligibility.json"
    rules_path.write_text(json.dumps({"exclude_domains": ["noise.example"]}), encoding="utf-8")
    env = {
        "PB_URL": "http://127.0.0.1:8090",
        "PB_AUTH_EMAIL": "admin@example.org",
        "PB_PASSWORD": "test-password",
        "LLM_VPS_URL": "http://127.0.0.1:9999",
        "FREELLMAPI_API_KEY": "test-key",
        "ARCHIVIST_DATA_DIR": str(tmp_path / "data"),
        "ARCHIVIST_ARCHIVE_DIR": str(tmp_path / "archive"),
        "ARCHIVIST_LLM_ENABLED": "true",
        "ARCHIVIST_ELIGIBILITY_CONFIG": str(rules_path),
        "ARCHIVIST_INCLUDE_DOMAINS": "example.edu,Example.com",
        "ARCHIVIST_GITHUB_ALLOW": "issue,pull_request",
    }
    config = Config.load(env=env)
    assert config.eligibility_config == rules_path
    assert config.eligibility_rules.exclude_domains == ("noise.example",)
    assert config.eligibility_rules.include_domains == ("example.edu", "example.com")
    assert config.eligibility_rules.github_allow == ("issue", "pull_request")


def test_invalid_eligibility_config_reports_problem(tmp_path: Path) -> None:
    rules_path = tmp_path / "eligibility.json"
    rules_path.write_text(json.dumps({"rules": [{"action": "bogus"}]}), encoding="utf-8")
    env = {
        "PB_URL": "http://127.0.0.1:8090",
        "PB_AUTH_EMAIL": "admin@example.org",
        "PB_PASSWORD": "test-password",
        "LLM_VPS_URL": "http://127.0.0.1:9999",
        "FREELLMAPI_API_KEY": "test-key",
        "ARCHIVIST_ELIGIBILITY_CONFIG": str(rules_path),
    }
    config = Config.load(env=env, strict=False)
    assert any("eligibility" in problem for problem in config.problems)
