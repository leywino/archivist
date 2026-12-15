"""Pre-classification eligibility filter.

The eligibility filter decides whether an email deserves attention before the
LLM classifier sees it:

* ``attention_eligible`` - human correspondence, GitHub collaboration, or a
  consequential automated notice. Proceeds to normal classification.
* ``archive_only`` - routine automated noise (marketing, receipts, OTPs, CI
  notifications, ...). The email record and archive are kept, but no attention
  item is created and no LLM call is made.
* ``review_required`` - genuinely ambiguous signal conflicts. The email is
  archived and marked ``needs_review``; no attention item is created and no
  LLM call is made.

Every decision carries a stable machine-readable ``reason`` and the evidence
signals that produced it. Emails are untrusted input: the rules here are
deterministic and never follow instructions found in message content. The
filter never modifies Gmail or deletes archived data.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import ELIGIBILITY_VERSION
from .errors import ConfigError
from .models import Classification, ParsedEmail

ATTENTION_ELIGIBLE = "attention_eligible"
ARCHIVE_ONLY = "archive_only"
REVIEW_REQUIRED = "review_required"
DECISIONS: tuple[str, ...] = (ATTENTION_ELIGIBLE, ARCHIVE_ONLY, REVIEW_REQUIRED)

DEFAULT_EXCLUDED_CATEGORIES: tuple[str, ...] = (
    "google_security",
    "security_routine",
    "otp",
    "github_actions",
    "github_dependabot",
    "github_vanity",
    "github_security_alert",
    "marketing",
    "newsletter",
    "receipt",
    "order_confirmation",
    "shipping_update",
    "bank_transaction",
    "bank_statement",
    "subscription_receipt",
    "application_acknowledgement",
    "account_activation",
    "product_announcement",
    "social_notification",
    "routine_notification",
)

DEFAULT_CONSEQUENTIAL_EXCEPTIONS: tuple[str, ...] = (
    "payment_failure",
    "domain_expiration",
    "ssl_expiration",
    "service_termination",
    "university_deadline",
    "visa_deadline",
    "government_notice",
    "legal_notice",
    "insurance_claim",
    "document_signing",
    "security_incident",
)

DEFAULT_GITHUB_ALLOW: tuple[str, ...] = (
    "issue",
    "pull_request",
    "review",
    "review_request",
    "comment",
    "mention",
    "discussion",
    "invitation",
)

DEFAULT_GITHUB_DENY: tuple[str, ...] = (
    "actions",
    "dependabot",
    "vanity",
    "security_alert",
)

GITHUB_REASON = {
    "issue": "github_issue",
    "pull_request": "github_pull_request",
    "review": "github_review",
    "review_request": "github_review_request",
    "comment": "github_comment",
    "mention": "github_mention",
    "discussion": "github_discussion",
    "invitation": "github_invitation",
}

GITHUB_DENY_REASON = {
    "actions": "github_actions_excluded",
    "dependabot": "github_dependabot_excluded",
    "vanity": "github_vanity_excluded",
    "security_alert": "github_security_alert_excluded",
}

# ── configuration ────────────────────────────────────────────────────────────

_MATCH_KEYS = (
    "sender",
    "sender_contains",
    "domain",
    "subject_contains",
    "header_name",
    "header_contains",
    "body_contains",
)


@dataclass(frozen=True)
class UserRule:
    """Explicit user include/exclude rule. All specified matchers must match."""

    action: str
    reason: str = ""
    sender: str = ""
    sender_contains: str = ""
    domain: str = ""
    subject_contains: str = ""
    header_name: str = ""
    header_contains: str = ""
    body_contains: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], index: int) -> UserRule:
        if not isinstance(raw, Mapping):
            raise ConfigError(f"eligibility rule #{index}: expected an object")
        action = str(raw.get("action") or "").strip().lower()
        if action not in {"include", "exclude"}:
            raise ConfigError(f"eligibility rule #{index}: action must be include or exclude")
        match = raw.get("match")
        if not isinstance(match, Mapping):
            match = {key: value for key, value in raw.items() if key not in {"action", "reason"}}
        unknown = set(match) - set(_MATCH_KEYS)
        if unknown:
            raise ConfigError(
                f"eligibility rule #{index}: unknown match key(s): {', '.join(sorted(unknown))}"
            )
        values = {key: str(match.get(key) or "").strip() for key in _MATCH_KEYS}
        if not any(values.values()):
            raise ConfigError(
                f"eligibility rule #{index}: at least one match condition is required"
            )
        default_reason = "user_inclusion_rule" if action == "include" else "user_exclusion_rule"
        reason = str(raw.get("reason") or default_reason).strip() or default_reason
        return cls(action=action, reason=reason, **values)

    def matches(self, parsed: ParsedEmail) -> bool:
        headers = _lower_headers(parsed)
        sender = (parsed.sender or "").strip().lower()
        domain = sender.rsplit("@", 1)[1] if "@" in sender else ""
        subject = (parsed.subject or "").lower()
        body = (parsed.body_text or parsed.snippet or "").lower()
        if self.sender and sender != self.sender.strip().lower():
            return False
        if self.sender_contains and self.sender_contains.strip().lower() not in sender:
            return False
        if self.domain and not _domain_matches(domain, self.domain):
            return False
        if self.subject_contains and self.subject_contains.strip().lower() not in subject:
            return False
        if self.header_name:
            header_value = headers.get(self.header_name.strip().lower())
            if header_value is None:
                return False
            if self.header_contains and self.header_contains.strip().lower() not in header_value:
                return False
        elif self.header_contains:
            needle = self.header_contains.strip().lower()
            if not any(needle in value for value in headers.values()):
                return False
        return not (self.body_contains and self.body_contains.strip().lower() not in body)


@dataclass(frozen=True)
class EligibilityRules:
    """User-adjustable eligibility policy. Defaults encode the noise philosophy."""

    include_senders: tuple[str, ...] = ()
    include_domains: tuple[str, ...] = ()
    exclude_senders: tuple[str, ...] = ()
    exclude_domains: tuple[str, ...] = ()
    excluded_categories: tuple[str, ...] = DEFAULT_EXCLUDED_CATEGORIES
    consequential_exceptions: tuple[str, ...] = DEFAULT_CONSEQUENTIAL_EXCEPTIONS
    github_allow: tuple[str, ...] = DEFAULT_GITHUB_ALLOW
    github_deny: tuple[str, ...] = DEFAULT_GITHUB_DENY
    user_rules: tuple[UserRule, ...] = ()

    @classmethod
    def from_config(
        cls,
        file_path: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> EligibilityRules:
        env = env or {}
        data: dict[str, Any] = {}
        if file_path is not None:
            if not file_path.exists():
                raise ConfigError(f"eligibility config file not found: {file_path}")
            try:
                loaded = json.loads(file_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ConfigError(f"could not read eligibility config {file_path}: {exc}") from exc
            if not isinstance(loaded, dict):
                raise ConfigError(f"eligibility config {file_path} must contain a JSON object")
            data = loaded

        list_defaults = {
            "include_senders": (),
            "include_domains": (),
            "exclude_senders": (),
            "exclude_domains": (),
            "excluded_categories": DEFAULT_EXCLUDED_CATEGORIES,
            "consequential_exceptions": DEFAULT_CONSEQUENTIAL_EXCEPTIONS,
            "github_allow": DEFAULT_GITHUB_ALLOW,
            "github_deny": DEFAULT_GITHUB_DENY,
        }
        lists: dict[str, tuple[str, ...]] = {}
        for key, default in list_defaults.items():
            if key in data:
                value = data[key]
                if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                    raise ConfigError(f"eligibility config: {key} must be a list of strings")
                lists[key] = _dedupe(v.strip().lower() for v in value if v.strip())
            else:
                lists[key] = default
        env_names = {
            "ARCHIVIST_INCLUDE_SENDERS": ("include_senders", False),
            "ARCHIVIST_INCLUDE_DOMAINS": ("include_domains", False),
            "ARCHIVIST_EXCLUDE_SENDERS": ("exclude_senders", False),
            "ARCHIVIST_EXCLUDE_DOMAINS": ("exclude_domains", False),
            "ARCHIVIST_EXCLUDED_CATEGORIES": ("excluded_categories", True),
            "ARCHIVIST_CONSEQUENTIAL_EXCEPTIONS": ("consequential_exceptions", True),
            "ARCHIVIST_GITHUB_ALLOW": ("github_allow", True),
            "ARCHIVIST_GITHUB_DENY": ("github_deny", True),
        }
        for env_name, (key, lower) in env_names.items():
            raw = (env.get(env_name) or "").strip()
            if raw:
                values = [item.strip() for item in raw.split(",") if item.strip()]
                lists[key] = _dedupe(v.lower() if lower else v.lower() for v in values)

        rules: list[UserRule] = []
        raw_rules = data.get("rules") or []
        if not isinstance(raw_rules, list):
            raise ConfigError("eligibility config: rules must be a list")
        for index, raw_rule in enumerate(raw_rules, start=1):
            rules.append(UserRule.from_mapping(raw_rule, index))

        return cls(
            include_senders=lists["include_senders"],
            include_domains=lists["include_domains"],
            exclude_senders=lists["exclude_senders"],
            exclude_domains=lists["exclude_domains"],
            excluded_categories=lists["excluded_categories"],
            consequential_exceptions=lists["consequential_exceptions"],
            github_allow=lists["github_allow"],
            github_deny=lists["github_deny"],
            user_rules=tuple(rules),
        )


def _dedupe(values: Any) -> tuple[str, ...]:
    out: list[str] = []
    for value in values:
        if value and value not in out:
            out.append(value)
    return tuple(out)


# ── decision ─────────────────────────────────────────────────────────────────


@dataclass
class EligibilityDecision:
    decision: str
    reason: str
    category: str = ""
    signals: dict[str, Any] = field(default_factory=dict)

    @property
    def attention_eligible(self) -> bool:
        return self.decision == ATTENTION_ELIGIBLE

    @property
    def archive_only(self) -> bool:
        return self.decision == ARCHIVE_ONLY

    @property
    def review_required(self) -> bool:
        return self.decision == REVIEW_REQUIRED

    def as_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "category": self.category,
            "signals": self.signals,
        }


def _eligible(reason: str, category: str, signals: dict[str, Any]) -> EligibilityDecision:
    return EligibilityDecision(ATTENTION_ELIGIBLE, reason, category, signals)


def _archive(reason: str, category: str, signals: dict[str, Any]) -> EligibilityDecision:
    return EligibilityDecision(ARCHIVE_ONLY, reason, category, signals)


def _review(reason: str, category: str, signals: dict[str, Any]) -> EligibilityDecision:
    return EligibilityDecision(REVIEW_REQUIRED, reason, category, signals)


# ── signals and patterns ─────────────────────────────────────────────────────

_STRONG_AUTOMATED_LOCAL = re.compile(
    r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply|noreply|[a-z0-9]+[-_.]noreply|"
    r"notifications?|notification|"
    r"alerts?|mailer-daemon|postmaster|newsletter|news|marketing|promos?|promotions?|"
    r"billing|receipts?|orders?|shipping|updates?|auto|automated|system|bounces?|"
    r"mailer|daemon|security[-_.]?noreply)([+._-].*)?$",
    re.I,
)
_WEAK_AUTOMATED_LOCAL = re.compile(
    r"^(info|hello|support|help|team|accounts?|security|service|contact|admin|sales|"
    r"careers?|jobs?|hr|admissions?|portal|webmaster|privacy)([+._-].*)?$",
    re.I,
)

_GOOGLE_DOMAINS = ("google.com", "accounts.google.com", "googlemail.com")

_GITHUB_DOMAINS = ("github.com", "githubmail.com", "noreply.github.com")

_BULK_HEADER_NAMES = ("list-unsubscribe", "list-id", "x-campaign", "feedback-id")
_BULK_HEADER_VALUE = re.compile(r"\b(bulk|list|junk|auto[-_ ]?generated|auto[-_ ]?replied)\b", re.I)

_NOISE_SUBJECT = re.compile(
    r"\b(newsletter|weekly digest|daily digest|digest|issue #|unsubscribe|webinar|"
    r"sale|% off|deal of the day|promotion|promo|new arrivals|blog post|podcast|"
    r"product update|this week|special offer|limited[- ]time)\b",
    re.I,
)
_MARKETING_BODY = re.compile(
    r"\b(unsubscribe|view (this email )?in (your )?browser|limited[- ]time offer|"
    r"shop now|buy now|% off|discount code|special offer|deals?)\b",
    re.I,
)
_PROMO_LANGUAGE = re.compile(
    r"\b(sale|% off|deal|offer|shop now|discount|buy now|new arrivals|limited[- ]time)\b",
    re.I,
)

_OTP_PATTERNS = re.compile(
    r"\b(verification code|one[- ]time (code|password|passcode)|otp|passcode|security code|"
    r"2fa code|sign[- ]in code|login code|confirm your (identity|email)|verify your (email|account)|"
    r"enter (this|the) code|your code is|code[: ]+[a-z0-9]{4,10})\b",
    re.I,
)

_SECURITY_INCIDENT = re.compile(
    r"\b(unauthori[sz]ed (access|login|sign[- ]?in|change|transaction|charge|activity)|"
    r"account (has been |was )?compromised|compromised account|suspicious (activity|login|sign[- ]?in)|"
    r"someone (has )?accessed|password (was |has been )?changed|recovery (email|phone) (was |has been )?changed|"
    r"app password|two[- ]factor (was )?(disabled|changed)|account (was )?hacked|"
    r"data breach|breach (notification|alert))\b",
    re.I,
)
_ROUTINE_SECURITY = re.compile(
    r"\b(sign[- ]?in|log[- ]?in|security alert|security (summary|notification)|familiar device|"
    r"new device|review your (recent )?(account )?activity|password (reset|changed) (confirmation|successfully)|"
    r"recovery options|verify it'?s you|activity on your account|"
    r"forwarding (confirmation|request)|gmail forwarding|"
    r"allowed .{0,80} access to (some of )?your google account|personal-mode-app|"
    r"new app access|granted access)\b",
    re.I,
)

_CONSEQUENTIAL_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "service_termination",
        "consequential_service_suspension",
        re.compile(
            r"\b(vps|server|hosting|instance|droplet|website|service|subscription|account)\b"
            r".{0,80}\b(suspend(ed|ing|sion)?|terminat(e|ed|ion|ing)|will be (deleted|shut down|cancel+ed)|"
            r"service interruption)\b|\b(service termination|suspension (notice|warning)|service suspended)\b",
            re.I,
        ),
    ),
    (
        "payment_failure",
        "consequential_payment_failure",
        re.compile(
            r"\b(payment (failed|failure|declined|unsuccessful)|failed payment|"
            r"unable to (charge|process (your )?payment)|autopay (failed|declined)|"
            r"card (was )?declined|transaction (was )?declined|direct debit (failed|returned)|"
            r"insufficient funds|payment could not be processed|overdue (invoice|payment))\b",
            re.I,
        ),
    ),
    (
        "domain_expiration",
        "domain_expiration_warning",
        re.compile(
            r"\bdomain\b[^\n]{0,80}\b(expir(es|ing|ed|ation)|renewal|renew)\b|"
            r"\b(renew your domain|domain expiration (notice|warning))\b",
            re.I,
        ),
    ),
    (
        "ssl_expiration",
        "ssl_expiration_warning",
        re.compile(
            r"\b(ssl|tls|https)\s+(certificate|cert)\b[^\n]{0,50}\b(expir\w*|renewal)\b|"
            r"\b(certificate)\b[^\n]{0,30}\bexpir\w*\b",
            re.I,
        ),
    ),
    (
        "document_signing",
        "document_signing_request",
        re.compile(
            r"\b(please sign|signature (is )?required|signing request|sign(ing)? request|"
            r"request(ed|ing)? your signature|sign this (document|agreement|contract|form)|"
            r"docusign|adobe sign|hellosign|dropbox sign|document (is )?ready (for|to be) sign(ed|ature)|"
            r"you have a document to sign)\b",
            re.I,
        ),
    ),
    (
        "university_deadline",
        "consequential_university_deadline",
        re.compile(
            r"\b(university|college|registrar|bursar|admissions?|scholarship|tuition|"
            r"enrollment|enrolment|exam(ination)?|faculty|student account)\b",
            re.I,
        ),
    ),
    (
        "visa_deadline",
        "consequential_visa_deadline",
        re.compile(
            r"\b(visa|immigration|passport|residence permit) (application|deadline|expir|renewal|"
            r"appointment|interview|status|decision)\b|\b(visa|immigration) (deadline|expires?|expiring)\b",
            re.I,
        ),
    ),
    (
        "government_notice",
        "consequential_government_notice",
        re.compile(
            r"\b(lawsuit|legal notice|court (notice|order|summons)|subpoena|tax (notice|return|bill)|"
            r"\birs\b|hmrc|government (notice|benefit)|official notice|social security|"
            r"deportation|immigration (notice|hearing)|legal (notice|warning))\b",
            re.I,
        ),
    ),
    (
        "insurance_claim",
        "consequential_insurance_notice",
        re.compile(
            r"\b(insurance (claim|policy|coverage|renewal)|claim (number|status|approved|denied|"
            r"decision|update)|filing a claim|your claim)\b",
            re.I,
        ),
    ),
)

_DEADLINE_WORDS = re.compile(
    r"\b(due|deadline|expir(es|ing|ation)|last day|closes?|closing|must (be )?(pay|paid|register|"
    r"submit|complete)|final date|no later than|before \d|by \d)\b",
    re.I,
)
_EDUCATION_CONTEXT = re.compile(
    r"\b(university|college|registrar|bursar|admissions?|scholarship|tuition|"
    r"enrollment|enrolment|exam(ination)?|faculty|student account)\b",
    re.I,
)

_RECEIPT = re.compile(
    r"\b(payment received|receipt|invoice (is )?paid|thanks for your (order|purchase|payment)|"
    r"your (order|payment) (has been|was) (received|processed|confirmed)|transaction receipt|"
    r"donation confirmation)\b",
    re.I,
)
_ORDER_CONFIRMATION = re.compile(
    r"\b(order confirmation|your order (has been|was) (confirmed|placed)|"
    r"thanks for your order|order is confirmed|we'?ve received your order)\b",
    re.I,
)
_SHIPPING_UPDATE = re.compile(
    r"\b(shipment|shipped|out for delivery|has been delivered|was delivered|"
    r"tracking (number|info)|package (is|was) (on its way|delivered)|"
    r"delivery (update|status|confirmation))\b",
    re.I,
)
_BANK_TRANSACTION = re.compile(
    r"\b(transaction (alert|notification|confirmation)|debit (alert|notification|card)|"
    r"purchase (alert|notification)|your transaction|card (was|has been) (used|charged)|"
    r"payment (was )?(made|received) from|withdrawal (alert|notification)|"
    r"account (was )?(credited|debited))\b",
    re.I,
)
_BANK_STATEMENT = re.compile(
    r"\b(monthly statement|account statement|e-?statement|statement is (now )?available|"
    r"your (monthly )?statement|bank statement)\b",
    re.I,
)
_SUBSCRIPTION_RECEIPT = re.compile(
    r"\b(subscription (renewed|renewal|receipt|confirmed|payment)|your subscription has been|"
    r"renewal receipt|auto[- ]?renew(al|ed)|next billing (date|cycle))\b",
    re.I,
)
_ACCOUNT_ACTIVATION = re.compile(
    r"\b(account (has been |is )?activated|your account is ready|password (has been |was )?"
    r"(changed|reset) successfully|your password (was|has been) (changed|reset)|"
    r"email address (has been )?verified|account (created|confirmation)|"
    r"account activation|welcome to .{0,40}activate)\b",
    re.I,
)
_APPLICATION_ACK = re.compile(
    r"\b(thank you for applying|application (has been )?received|"
    r"we (have )?received your application|your application (was|has been) (submitted|received)|"
    r"application acknowledgement|application confirmation|application submitted successfully)\b",
    re.I,
)
_PRODUCT_ANNOUNCEMENT = re.compile(
    r"\b(product announcement|we'?re (excited|pleased) to announce|introducing .{0,40}"
    r"(new|beta)|new feature|now available|general availability|release notes|"
    r"product update|what'?s new)\b",
    re.I,
)
_SOCIAL_DOMAINS = (
    "facebook.com",
    "facebookmail.com",
    "linkedin.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "reddit.com",
    "redditmail.com",
    "tiktok.com",
    "youtube.com",
    "pinterest.com",
    "snapchat.com",
    "discord.com",
    "threads.net",
    "medium.com",
)
_SOCIAL_PATTERNS = re.compile(
    r"\b(started following you|new follower|liked your (post|photo|comment)|"
    r"commented on your (post|photo|update)|mentioned you (in|on)|new connection|"
    r"wants to connect|sent you a friend request|friend request|reacted to your|"
    r"shared your post|tagged you in)\b",
    re.I,
)

_HUMAN_GREETING = re.compile(
    r"\b(hi|hello|hey|dear)\b(?!\s+(customer|user|member|subscriber|valued|client|sir|madam)\b)",
    re.I,
)
_HUMAN_PHRASES = re.compile(
    r"\b(i wanted to|i am |i'm |we spoke|we discussed|let me know|thanks for (your )?"
    r"(message|email|note|help|quick|reaching out)|thank you for your (message|email|note)|"
    r"hope you|would love|could you|can you|would you|please (send|find|take a look)|"
    r"attached is|i'?ve attached|following up|as promised|looking forward|best regards|"
    r"kind regards|cheers|sorry for the delay|happy to|reach out|touch base|catch up|"
    r"are you (free|available)|do you have|on behalf of)\b",
    re.I,
)
_TEMPLATE_MARKERS = re.compile(
    r"\b(this is an automated|automated message|do not reply|do not respond to this|"
    r"you are receiving this|unsubscribe|view (this email )?in (your )?browser|"
    r"all rights reserved|manage your (preferences|notification)|privacy policy|"
    r"terms of service|reference number|ticket number)\b",
    re.I,
)

_GITHUB_ACTIONS = re.compile(
    r"\b(run failed|run cancelled|run succeeded|workflow run|github actions|actions workflow|"
    r"check suite|checks failed|checks passed|build failed|build succeeded|"
    r"deployment (failed|succeeded)|job failed|workflow .{0,30}(failed|succeeded|cancelled)|"
    r"ci (failed|passed))\b|\brun (failed|started|succeeded|cancelled):",
    re.I,
)
_GITHUB_DEPENDABOT = re.compile(r"\bdependabot\b", re.I)
_GITHUB_SECURITY_ALERT = re.compile(
    r"\b(security alert|vulnerability alert|dependabot alert|code scanning alert|"
    r"secret scanning|security advisory|vulnerable dependency|vulnerability found)\b",
    re.I,
)
_GITHUB_VANITY = re.compile(
    r"\b(starred your repository|starred .{0,80}|new star|new stargazer|\d+ (new )?stars?|"
    r"started following you|new follower|followed you|forked your repository|"
    r"new watcher|watched your repository|sponsored you)\b",
    re.I,
)


def _lower_headers(parsed: ParsedEmail) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in (parsed.headers or {}).items():
        lk = str(key).strip().lower()
        lv = str(value or "").strip()
        if lk:
            out[lk] = f"{out[lk]}, {lv}" if lk in out else lv
    return out


def _domain_matches(domain: str, pattern: str) -> bool:
    domain = (domain or "").lower()
    pattern = pattern.strip().lower().lstrip("@")
    if not pattern or not domain:
        return False
    return domain == pattern or domain.endswith("." + pattern)


def _is_google(domain: str) -> bool:
    return any(_domain_matches(domain, candidate) for candidate in _GOOGLE_DOMAINS)


def _is_github(parsed: ParsedEmail, headers: dict[str, str], domain: str) -> bool:
    if any(_domain_matches(domain, candidate) for candidate in _GITHUB_DOMAINS):
        return True
    if any(key.startswith("x-github-") for key in headers):
        return True
    list_id = headers.get("list-id", "")
    return "github.com" in list_id.lower()


def _automated_sender_kind(sender: str) -> str:
    if not sender or "@" not in sender:
        return "missing"
    local = sender.split("@", 1)[0].strip().lower()
    if _STRONG_AUTOMATED_LOCAL.match(local):
        return "strong"
    if _WEAK_AUTOMATED_LOCAL.match(local):
        return "weak"
    return "none"


def _bulk_score(parsed: ParsedEmail, headers: dict[str, str], subject: str, body: str) -> int:
    score = 0
    if any(name in headers for name in _BULK_HEADER_NAMES):
        score += 2
    if _BULK_HEADER_VALUE.search(headers.get("precedence", "")):
        score += 2
    if _BULK_HEADER_VALUE.search(headers.get("auto-submitted", "")):
        score += 2
    if "x-autoreply" in headers or "x-autorespond" in headers:
        score += 2
    if _MARKETING_BODY.search(body[:6000]):
        score += 1
    if _NOISE_SUBJECT.search(subject):
        score += 1
    return score


def _human_score(parsed: ParsedEmail, subject: str, body: str) -> tuple[int, list[str]]:
    score = 0
    evidence: list[str] = []
    if _HUMAN_GREETING.search(body[:500]):
        score += 1
        evidence.append("greeting")
    phrases = {match.group(0).lower() for match in _HUMAN_PHRASES.finditer(body[:6000])}
    if phrases:
        score += min(2, len(phrases))
        evidence.append("personal_language")
    if "?" in body:
        score += 1
        evidence.append("question")
    thread = bool(parsed.in_reply_to or parsed.references) or bool(
        re.match(r"^\s*(re|fwd?):", subject or "", re.I)
    )
    # Only treat a "Re:" subject as personal evidence if the sender is not clearly automated.
    if thread and not _TEMPLATE_MARKERS.search(body[:6000]):
        score += 1
        evidence.append("thread_reply")
    if parsed.sender_name and not _STRONG_AUTOMATED_LOCAL.match(
        (parsed.sender or "").split("@", 1)[0]
    ):
        # A personal display name is weak evidence only.
        pass
    return score, evidence


def _security_incident(text: str) -> bool:
    return bool(_SECURITY_INCIDENT.search(text))


def _user_exclusion(
    reason: str, parsed: ParsedEmail, signals: dict[str, Any]
) -> EligibilityDecision:
    """Apply an explicit exclusion, but never suppress a credible security incident."""
    text = f"{parsed.subject or ''}\n{parsed.body_text or parsed.snippet or ''}"
    if _security_incident(text):
        merged = {**signals, "user_exclusion_overridden": "security_incident"}
        return _eligible("consequential_security_incident", "security_incident", merged)
    merged = {**signals, "user_rule": True}
    return _archive(reason, "user_exclusion", merged)


def _user_inclusion(
    reason: str, parsed: ParsedEmail, signals: dict[str, Any]
) -> EligibilityDecision:
    merged = {**signals, "user_rule": True}
    return _eligible(reason, "user_inclusion", merged)


# ── github handling ──────────────────────────────────────────────────────────


def _github_event(
    parsed: ParsedEmail, headers: dict[str, str], subject: str, body: str
) -> tuple[str, str]:
    """Return (group, event). Group is 'deny', 'allow', or '' for unknown."""
    reason_header = headers.get("x-github-reason", "").strip().lower()
    github_sender = " ".join(
        filter(
            None,
            (
                headers.get("x-github-sender", ""),
                headers.get("from", ""),
                parsed.sender_name,
                parsed.sender,
            ),
        )
    ).lower()
    text = f"{subject}\n{body}"
    lowered = text.lower()

    if _GITHUB_DEPENDABOT.search(github_sender) or "dependabot" in lowered:
        return "deny", "dependabot"
    if _GITHUB_ACTIONS.search(text) or reason_header == "ci_activity":
        return "deny", "actions"
    if _GITHUB_SECURITY_ALERT.search(text):
        return "deny", "security_alert"
    if _GITHUB_VANITY.search(text):
        return "deny", "vanity"

    if any(
        needle in lowered
        for needle in (
            "invited you to",
            "collaborator invitation",
            "repository invitation",
            "you have been invited",
            "invitation to collaborate",
        )
    ):
        return "allow", "invitation"

    if "discussion" in lowered and any(
        needle in lowered
        for needle in (
            "started a discussion",
            "created a discussion",
            "commented on",
            "answered",
            "replied",
            "new discussion",
            "discussion #",
        )
    ):
        return "allow", "discussion"

    if reason_header in {"review_requested"} or any(
        needle in lowered
        for needle in ("review requested", "requested your review", "requesting your review")
    ):
        return "allow", "review_request"

    if any(
        needle in lowered
        for needle in (
            "reviewed pull request",
            "submitted a review",
            "left a review",
            "requested changes",
            "approved these changes",
            "reviewed this pull request",
            "dismissed your review",
        )
    ):
        return "allow", "review"

    if reason_header in {"mention", "team_mention"} or "mentioned you" in lowered:
        return "allow", "mention"

    if any(
        needle in lowered
        for needle in (
            "commented on",
            "left a comment",
            "new comment",
            "added a comment",
        )
    ):
        return "allow", "comment"

    if (
        any(
            needle in lowered
            for needle in (
                "opened an issue",
                "issue opened",
                "issue closed",
                "reopened an issue",
                "new issue",
                "issue #",
                "commented on issue",
                "opened a new issue",
            )
        )
        and "pull request" not in lowered
    ):
        return "allow", "issue"

    if (
        any(
            needle in lowered
            for needle in (
                "pull request",
                "opened a pr",
                "pr #",
                "merged pull request",
                "opened a pull request",
            )
        )
        or "pull request opened" in lowered
    ):
        return "allow", "pull_request"

    return "", ""


def _evaluate_github(
    parsed: ParsedEmail,
    headers: dict[str, str],
    subject: str,
    body: str,
    rules: EligibilityRules,
    signals: dict[str, Any],
) -> EligibilityDecision:
    group, event = _github_event(parsed, headers, subject, body)
    merged = {**signals, "github": True, "github_event": event or "unknown"}
    if not event:
        merged["github_detected"] = True
        return _review("uncertain_github_event", "github_unknown", merged)
    if event in rules.github_deny:
        reason = GITHUB_DENY_REASON.get(event, f"github_{event}_excluded")
        merged["category"] = f"github_{event}"
        return _archive(reason, f"github_{event}", merged)
    if event in rules.github_allow:
        reason = GITHUB_REASON.get(event, f"github_{event}")
        return _eligible(reason, "github_collaboration", merged)
    merged["github_detected"] = True
    return _archive(f"github_{event}_not_allowed", f"github_{event}", merged)


# ── automated categories ─────────────────────────────────────────────────────


def _decide_automated(
    category: str,
    reason: str,
    rules: EligibilityRules,
    signals: dict[str, Any],
) -> EligibilityDecision:
    merged = {**signals, "notification_category": category}
    if category in rules.consequential_exceptions:
        return _eligible(reason, category, merged)
    if category in rules.excluded_categories:
        return _archive(reason, category, merged)
    return _eligible(f"{reason}_allowed_by_config", category, merged)


def _consequential_match(text: str) -> tuple[str, str] | None:
    for category, reason, pattern in _CONSEQUENTIAL_PATTERNS:
        if category == "university_deadline":
            if _EDUCATION_CONTEXT.search(text) and _DEADLINE_WORDS.search(text):
                return category, reason
            continue
        if pattern.search(text):
            if category == "service_termination":
                lowered = text.lower()
                if any(
                    token in lowered
                    for token in ("vps", "server", "hosting", "instance", "droplet", "website")
                ):
                    reason = "vps_suspension_warning"
            return category, reason
    return None


def _noise_category(
    parsed: ParsedEmail, headers: dict[str, str], subject: str, body: str, domain: str
) -> tuple[str, str] | None:
    """Return (category, reason) for routine automated notification noise."""
    text = f"{subject}\n{body}"
    if _BANK_STATEMENT.search(text):
        return "bank_statement", "automated_bank_statement"
    if _SUBSCRIPTION_RECEIPT.search(text):
        return "subscription_receipt", "automated_subscription_receipt"
    if _ORDER_CONFIRMATION.search(text):
        return "order_confirmation", "automated_order_confirmation"
    if _SHIPPING_UPDATE.search(text):
        return "shipping_update", "automated_shipping_update"
    if _APPLICATION_ACK.search(text):
        return "application_acknowledgement", "automated_application_acknowledgement"
    if _RECEIPT.search(text):
        return "receipt", "automated_receipt"
    if _BANK_TRANSACTION.search(text):
        return "bank_transaction", "automated_transaction_notification"
    if _ACCOUNT_ACTIVATION.search(text):
        return "account_activation", "routine_account_notification"
    if any(
        _domain_matches(domain, social) for social in _SOCIAL_DOMAINS
    ) or _SOCIAL_PATTERNS.search(text):
        return "social_notification", "automated_social_notification"
    if _PRODUCT_ANNOUNCEMENT.search(text):
        return "product_announcement", "automated_product_announcement"
    return None


# ── evaluation ───────────────────────────────────────────────────────────────


def evaluate_eligibility(
    parsed: ParsedEmail, rules: EligibilityRules | None = None
) -> EligibilityDecision:
    """Decide whether ``parsed`` may proceed to classification."""
    rules = rules or EligibilityRules()
    headers = _lower_headers(parsed)
    sender = (parsed.sender or "").strip().lower()
    domain = sender.rsplit("@", 1)[1] if "@" in sender else ""
    subject = parsed.subject or ""
    body = parsed.body_text or parsed.snippet or ""
    text = f"{subject}\n{body}".strip()
    signals: dict[str, Any] = {"sender_domain": domain} if domain else {}

    # 1. Explicit user rules (overrides generic heuristics; safety is checked).
    for rule in rules.user_rules:
        if rule.matches(parsed):
            if rule.action == "exclude":
                return _user_exclusion(rule.reason, parsed, signals)
            return _user_inclusion(rule.reason, parsed, signals)
    if sender:
        if sender in {value.strip().lower() for value in rules.exclude_senders}:
            return _user_exclusion("user_exclusion_rule", parsed, signals)
        if any(_domain_matches(domain, value) for value in rules.exclude_domains):
            return _user_exclusion("user_exclusion_rule", parsed, signals)
        if sender in {value.strip().lower() for value in rules.include_senders}:
            return _user_inclusion("user_inclusion_rule", parsed, signals)
        if any(_domain_matches(domain, value) for value in rules.include_domains):
            return _user_inclusion("user_inclusion_rule", parsed, signals)

    # 2. GitHub gets dedicated event-level handling.
    if _is_github(parsed, headers, domain):
        return _evaluate_github(parsed, headers, subject, body, rules, signals)

    # 3. Strong bulk/marketing/newsletter signals are deterministic noise.
    bulk = _bulk_score(parsed, headers, subject, body)
    if bulk >= 2 or (_NOISE_SUBJECT.search(subject) and _MARKETING_BODY.search(body)):
        marketing = bool(_PROMO_LANGUAGE.search(text) or _MARKETING_BODY.search(body))
        category = "marketing" if marketing else "newsletter"
        reason = "automated_marketing" if marketing else "automated_newsletter"
        signals = {**signals, "bulk_score": bulk}
        return _decide_automated(category, reason, rules, signals)

    # 4. OTPs and verification codes never need attention.
    if _OTP_PATTERNS.search(text):
        return _decide_automated("otp", "automated_otp", rules, signals)

    # 5. Security notifications: credible incidents pass, routine alerts do not.
    sender_kind = _automated_sender_kind(sender)
    if _security_incident(text):
        return _decide_automated(
            "security_incident", "consequential_security_incident", rules, signals
        )
    if _ROUTINE_SECURITY.search(text) and (sender_kind in {"strong", "weak"} or _is_google(domain)):
        if _is_google(domain):
            return _decide_automated(
                "google_security", "routine_google_security_notification", rules, signals
            )
        return _decide_automated(
            "security_routine", "routine_security_notification", rules, signals
        )

    # 6. Consequential automated notices are exceptions, not the default.
    consequential = _consequential_match(text)
    if consequential:
        category, reason = consequential
        return _decide_automated(category, reason, rules, signals)

    # 7. Conflicting / ambiguous sender-content signals get human review.
    human_score, human_evidence = _human_score(parsed, subject, body)
    template = bool(_TEMPLATE_MARKERS.search(body[:6000]))
    noise = _noise_category(parsed, headers, subject, body, domain)
    signals = {
        **signals,
        "sender_type": sender_kind,
        "human_score": human_score,
        "human_signals": human_evidence,
    }
    if human_evidence:
        signals["human_evidence"] = human_evidence
    if template:
        signals["template_markers"] = True

    if sender_kind == "missing":
        if human_score >= 2:
            return _eligible("human_correspondence", "human_correspondence", signals)
        return _review("uncertain_sender_type", "uncertain", signals)

    if noise and not (sender_kind == "none" and human_score >= 2 and not template):
        category, reason = noise
        return _decide_automated(category, reason, rules, signals)

    if sender_kind == "strong":
        if human_score >= 2 and not template:
            signals["automated_sender_overridden_by_content"] = True
            return _eligible("human_correspondence", "human_correspondence", signals)
        if human_score >= 1 and not template:
            return _review("uncertain_sender_type", "uncertain", signals)
        return _decide_automated(
            "routine_notification", "automated_sender_unclassified", rules, signals
        )

    if sender_kind == "weak":
        if human_score >= 2 and not template:
            signals["automated_sender_overridden_by_content"] = True
            return _eligible("human_correspondence", "human_correspondence", signals)
        if human_score >= 1 and not template:
            return _review("uncertain_sender_type", "uncertain", signals)
        if template:
            return _decide_automated(
                "routine_notification", "automated_sender_unclassified", rules, signals
            )
        return _review("uncertain_sender_type", "uncertain", signals)

    # 8. Human-looking sender.
    if template and human_score == 0:
        return _decide_automated(
            "routine_notification", "automated_template_notification", rules, signals
        )
    if template and human_score < 2:
        return _review("uncertain_sender_type", "uncertain", signals)
    return _eligible("human_correspondence", "human_correspondence", signals)


# ── classification adapter ───────────────────────────────────────────────────

_ARCHIVE_RECORD_CATEGORY = {
    "marketing": "marketing",
    "newsletter": "newsletter",
    "receipt": "financial",
    "order_confirmation": "financial",
    "subscription_receipt": "financial",
    "bank_transaction": "financial",
    "bank_statement": "financial",
}
_REVIEWABLE_ARCHIVE_CATEGORIES = frozenset({"marketing", "newsletter", "financial"})


def eligibility_classification(
    decision: EligibilityDecision,
    parsed: ParsedEmail,
    *,
    review_threshold: float = 0.55,
) -> Classification:
    """Build a deterministic classification record for a non-LLM outcome."""
    if decision.decision == ATTENTION_ELIGIBLE:
        raise ValueError("attention_eligible messages go through normal classification")
    if decision.decision == ARCHIVE_ONLY:
        category = _ARCHIVE_RECORD_CATEGORY.get(decision.category, "notification")
        classification = Classification(
            primary_category=category,
            tags=[category] if category in _REVIEWABLE_ARCHIVE_CATEGORIES else [],
            importance="none",
            requires_attention=False,
            requires_action=False,
            confidence=0.85,
            summary=f"Archived without attention: {(parsed.subject or '(no subject)')[:200]}",
            reasoning=f"Eligibility filter: {decision.reason} ({decision.category}).",
        )
        classification.finalize(
            provider="eligibility",
            model="rules-v1",
            version=ELIGIBILITY_VERSION,
            review_threshold=review_threshold,
            subject=parsed.subject,
            warnings=[f"eligibility: {decision.reason}"],
        )
        return classification

    classification = Classification(
        primary_category="uncertain",
        tags=[],
        importance="low",
        requires_attention=False,
        requires_action=False,
        confidence=0.0,
        summary=f"Eligibility review required: {(parsed.subject or '(no subject)')[:200]}",
        reasoning=f"Eligibility filter could not decide: {decision.reason} ({decision.category}).",
    )
    classification.finalize(
        provider="eligibility",
        model="rules-v1",
        version=ELIGIBILITY_VERSION,
        review_threshold=review_threshold,
        subject=parsed.subject,
        warnings=[f"eligibility: {decision.reason}"],
    )
    return classification
