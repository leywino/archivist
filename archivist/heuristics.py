"""Deterministic fallback classifier.

Heuristics keep The Archivist operational when the LLM is unavailable. They are
intentionally conservative: strong, evidence-based rules score 0.6–0.8; anything
ambiguous stays ``uncertain`` with low confidence and enters human review.

These rules never delete, archive, or modify Gmail messages, and they never
pretend to match LLM extraction quality.
"""

from __future__ import annotations

import re
from datetime import date

from .models import (
    ActionItem,
    Classification,
    Deadline,
    FinancialDetail,
    ParsedEmail,
)

MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9, "october": 10,
    "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}
MONTH_RE = "|".join(sorted(MONTHS, key=len, reverse=True))

SECURITY_PATTERNS: tuple[tuple[re.Pattern[str], str, str, bool], ...] = (
    (re.compile(r"\b(fraud|unauthori[sz]ed (transaction|access|login|charge)|suspicious (activity|login|sign[- ]?in)|account (has been )?compromised)\b", re.I), "critical", "fraud or unauthorized access", True),
    (re.compile(r"\b(password (reset|change)|reset your password|new (sign[- ]?in|login)|unusual (sign[- ]?in|login)|security alert|account (has been )?(locked|suspended|disabled))\b", re.I), "high", "account security notice", True),
    (re.compile(r"\b(verification code|one[- ]time (code|password)|2fa code|confirm your (identity|email)|verify your (identity|account|email))\b", re.I), "high", "identity verification request", True),
    (re.compile(r"\b(email forwarding (confirmation|request)|forwarding confirmation|granted access|new app access|access to your (google )?account)\b", re.I), "high", "account access or forwarding change", True),
)

LEGAL_PATTERNS = re.compile(
    r"\b(lawsuit|legal notice|court (notice|order|summons)|subpoena|tax (notice|return|bill)|"
    r"\birs\b|hmrc|immigration|visa application|deportation|social security|"
    r"government (notice|benefit)|official notice)\b",
    re.I,
)
EDUCATION_PATTERNS = re.compile(
    r"\b(university|college|scholarship|tuition|enrollment|enrolment|transcript|"
    r"registrar|academic advisor|course registration|student account)\b",
    re.I,
)
EMPLOYMENT_PATTERNS = re.compile(
    r"\b(job offer|offer letter|interview|recruiter|hiring manager|application status|"
    r"onboarding|employment contract|background check)\b",
    re.I,
)
TRAVEL_PATTERNS = re.compile(
    r"\b(flight|boarding pass|itinerary|hotel reservation|booking confirmation|"
    r"check[- ]in|departure|reservation)\b",
    re.I,
)
TRAVEL_DISRUPTION = re.compile(r"\b(cancell?ed|delayed|gate change|rebook|refund)\b", re.I)

PAYMENT_DUE_PATTERNS = re.compile(
    r"\b(payment (is )?due|amount due|balance due|past due|overdue|invoice (is )?due|"
    r"pay(ment)? by|autopay (failed|declined)|failed payment|final notice)\b",
    re.I,
)
RECEIPT_PATTERNS = re.compile(
    r"\b(receipt|order confirmation|your order|purchase confirmation|payment received|"
    r"thanks for your (order|purchase)|refund (has been )?(issued|processed))\b",
    re.I,
)
REFUND_PATTERNS = re.compile(r"\b(refund|reimbursement|credit (has been|was) issued)\b", re.I)
NOTIFICATION_PATTERNS = re.compile(
    r"\b(shipment|shipped|delivered|out for delivery|tracking number|package|"
    r"appointment (reminder|confirmed)|reminder:)\b",
    re.I,
)
DEADLINE_CONTEXT = re.compile(
    r"\b(due|deadline|expires?|expiration|closes?|closing|ends?|last day|no later than|"
    r"must (be )?(submitted|received|paid)|before|by|within)\b",
    re.I,
)
ACTION_PATTERNS = re.compile(
    r"\b(please|kindly|you (must|need to|are required to)|action required|submit|upload|"
    r"send (us|back)|complete|confirm|verify|renew|sign|schedule|respond|reply|pay)\b",
    re.I,
)
NOISE_SUBJECT = re.compile(
    r"\b(newsletter|weekly digest|daily digest|digest|issue #|unsubscribe|webinar|"
    r"sale|% off|deal of the day|promotion|promo|new arrivals|blog post|podcast|"
    r"product update|this week)\b",
    re.I,
)
MARKETING_BODY = re.compile(
    r"\b(unsubscribe|view (this email )?in (your )?browser|limited[- ]time offer|"
    r"shop now|buy now|% off|discount code|special offer|deals?)\b",
    re.I,
)
AUTOMATED_SENDER = re.compile(
    r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|notifications?|newsletter|news|marketing|"
    r"updates?|billing|receipts?|support|hello|info|team)@",
    re.I,
)
PERSONAL_LANGUAGE = re.compile(
    r"\b(i |we |let me know|let's|thanks for|thank you for your (message|email)|"
    r"hope you|would love|catch up|sorry for the delay)\b",
    re.I,
)
REFERENCE_RE = re.compile(
    r"\b((?:INV|ORD|REF|CASE|TICKET|APPLICATION|APP|ACCOUNT|POLICY|CLAIM|BOOKING)"
    r"[-:# ]?[A-Z0-9]{4,20})\b"
)

CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "¥": "JPY"}
AMOUNT_RE = re.compile(
    r"(?:(?P<sym>[$€£₹¥])\s?(?P<a1>\d[\d,]*(?:\.\d{1,2})?))|"
    r"(?:(?P<a2>\d[\d,]*(?:\.\d{1,2})?)\s?(?P<code>USD|EUR|GBP|INR|JPY|CAD|AUD))",
    re.I,
)
ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
DMY_RE = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b")
DAY_MONTH_RE = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({MONTH_RE})\.?,?\s*(\d{{4}})?\b", re.I)
MONTH_DAY_RE = re.compile(rf"\b({MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s*(\d{{4}})?\b", re.I)


def _parse_date(text: str) -> tuple[date | None, bool]:
    """Return (normalized date or None, ambiguous)."""
    iso = ISO_DATE_RE.search(text)
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3))), False
        except ValueError:
            return None, True
    dmy = DMY_RE.search(text)
    if dmy:
        first, second, year = int(dmy.group(1)), int(dmy.group(2)), int(dmy.group(3))
        ambiguous = first <= 12 and second <= 12
        day, month = (second, first) if first <= 12 and second > 12 else (first, second)
        if month > 12 or day > 31:
            return None, True
        try:
            return date(year, month, day), ambiguous
        except ValueError:
            return None, True
    day_month = DAY_MONTH_RE.search(text)
    if day_month:
        month = MONTHS.get(day_month.group(2).lower())
        if month:
            year_text = day_month.group(3)
            if year_text:
                try:
                    return date(int(year_text), month, int(day_month.group(1))), False
                except ValueError:
                    return None, True
            return None, True
    month_day = MONTH_DAY_RE.search(text)
    if month_day:
        month = MONTHS.get(month_day.group(1).lower())
        year_text = month_day.group(3)
        if month and year_text:
            try:
                return date(int(year_text), month, int(month_day.group(2))), False
            except ValueError:
                return None, True
        if month:
            return None, True
    return None, False


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", normalize_for_rules(text))
    return [p.strip() for p in parts if p and p.strip()]


def normalize_for_rules(text: str) -> str:
    return re.sub(r"[ \t]+", " ", text or "").strip()


def _matched_date_text(text: str) -> str | None:
    for pattern in (ISO_DATE_RE, DMY_RE, DAY_MONTH_RE, MONTH_DAY_RE):
        match = pattern.search(text)
        if match:
            return match.group(0).strip()
    return None


def find_deadlines(parsed: ParsedEmail, limit: int = 3) -> list[Deadline]:
    text = f"{parsed.subject}\n{parsed.body_text[:8000]}"
    out: list[Deadline] = []
    for sentence in _sentences(text):
        if not DEADLINE_CONTEXT.search(sentence):
            continue
        if not (
            ISO_DATE_RE.search(sentence)
            or DMY_RE.search(sentence)
            or DAY_MONTH_RE.search(sentence)
            or MONTH_DAY_RE.search(sentence)
            or re.search(r"\bwithin \d+\s+(days?|weeks?|hours?)\b", sentence, re.I)
        ):
            continue
        found, ambiguous = _parse_date(sentence)
        relative = re.search(r"\bwithin \d+\s+(days?|weeks?|hours?)\b", sentence, re.I)
        matched_text = _matched_date_text(sentence)
        date_text = matched_text or (relative.group(0) if relative else None)
        if not date_text:
            date_text = sentence[:120]
            ambiguous = True
        out.append(
            Deadline(
                description=sentence[:400],
                date_iso=found,
                date_text=date_text,
                ambiguous=ambiguous,
                confidence=0.6 if found and not ambiguous else 0.45,
            )
        )
        if len(out) >= limit:
            break
    return out


def find_amounts(text: str) -> list[tuple[float, str, str]]:
    """Return (amount, currency, source) tuples; no guessing when currency is absent."""
    out: list[tuple[float, str, str]] = []
    for match in AMOUNT_RE.finditer(text):
        symbol = match.group("sym")
        raw = match.group("a1") or match.group("a2") or ""
        try:
            amount = float(raw.replace(",", ""))
        except ValueError:
            continue
        currency = CURRENCY_SYMBOLS.get(symbol or "", (match.group("code") or "").upper())
        if not currency:
            continue
        out.append((amount, currency, match.group(0).strip()))
        if len(out) >= 5:
            break
    return out


def find_action_items(text: str, deadlines: list[Deadline], limit: int = 3) -> list[ActionItem]:
    items: list[ActionItem] = []
    used_deadline: set[int] = set()
    for sentence in _sentences(text):
        if not ACTION_PATTERNS.search(sentence):
            continue
        if len(sentence) < 12:
            continue
        due = None
        due_text = None
        for index, deadline in enumerate(deadlines):
            if index in used_deadline:
                continue
            if deadline.date_text and deadline.date_text in sentence:
                due, due_text = deadline.date_iso, deadline.date_text
                used_deadline.add(index)
                break
        items.append(
            ActionItem(
                description=sentence[:500],
                due_date=due,
                due_text=due_text,
                confidence=0.5,
                source_text=sentence[:300],
            )
        )
        if len(items) >= limit:
            break
    return items


def _reference_numbers(text: str) -> list[str]:
    return list(dict.fromkeys(m.group(1).strip() for m in REFERENCE_RE.finditer(text)))[:10]


def _bulk_signals(parsed: ParsedEmail) -> int:
    headers = {k.lower(): v for k, v in parsed.headers.items()}
    score = 0
    if "list-unsubscribe" in headers:
        score += 2
    if (headers.get("precedence") or "").lower() in {"bulk", "list", "junk"}:
        score += 2
    if "list-id" in headers:
        score += 1
    if "x-campaign" in headers or "feedback-id" in headers:
        score += 1
    if MARKETING_BODY.search(parsed.body_text[:6000] or ""):
        score += 1
    if NOISE_SUBJECT.search(parsed.subject or ""):
        score += 1
    return score


def classify_heuristic(parsed: ParsedEmail, *, reason: str = "LLM unavailable") -> Classification:
    """Classify with deterministic rules; confidence is deliberately modest."""
    subject = parsed.subject or ""
    body = parsed.body_text[:8000] or parsed.snippet
    text = f"{subject}\n{body}"
    deadlines = find_deadlines(parsed)
    warnings = [f"heuristic fallback: {reason}"]

    security = next((rule for rule in SECURITY_PATTERNS if rule[0].search(text)), None)
    bulk = _bulk_signals(parsed)
    if security and not (bulk >= 3 and not SECURITY_PATTERNS[0][0].search(text)):
        _, importance, label, needs_action = security
        category = "account_security"
        items = find_action_items(body, deadlines)
        if not items and needs_action:
            items = [
                ActionItem(
                    description="Review the security notice and follow its instructions.",
                    confidence=0.55,
                )
            ]
        return Classification(
            primary_category=category,
            tags=["account_security"],
            importance=importance,
            requires_attention=True,
            requires_action=needs_action,
            confidence=0.68 if importance != "critical" else 0.75,
            summary=f"Possible {label}: {subject[:200]}",
            reasoning=f"Deterministic security keyword match ({label}).",
            action_items=items,
            deadlines=deadlines,
            reference_numbers=_reference_numbers(text),
            validation_warnings=warnings,
        )

    if bulk >= 2 or (NOISE_SUBJECT.search(subject) and MARKETING_BODY.search(body)):
        marketing = bool(
            re.search(r"\b(sale|% off|deal|offer|shop now|discount|new arrivals)\b", text, re.I)
        )
        category = "marketing" if marketing else "newsletter"
        return Classification(
            primary_category=category,
            tags=[category],
            importance="none",
            requires_attention=False,
            requires_action=False,
            confidence=0.8,
            summary=f"Bulk/marketing email: {subject[:200]}",
            reasoning="Bulk-mail headers or unsubscribe/promotional language.",
            validation_warnings=warnings,
        )

    if LEGAL_PATTERNS.search(text):
        due = bool(re.search(r"\b(respond|reply|pay|appear|submit|deadline|due)\b", text, re.I))
        return Classification(
            primary_category="legal",
            tags=["legal"],
            importance="high" if due else "medium",
            requires_attention=True,
            requires_action=due,
            confidence=0.66,
            summary=f"Legal or government notice: {subject[:200]}",
            reasoning="Deterministic legal/government keyword match.",
            action_items=find_action_items(body, deadlines) if due else [],
            deadlines=deadlines,
            reference_numbers=_reference_numbers(text),
            validation_warnings=warnings,
        )

    amounts = find_amounts(text)
    due_context = PAYMENT_DUE_PATTERNS.search(text)
    if not due_context and amounts and re.search(
        r"\b(due|owed|owe|balance|payment|invoice)\b", text, re.I
    ):
        due_context = True
    refund = REFUND_PATTERNS.search(text)
    education = EDUCATION_PATTERNS.search(text)
    if due_context or (refund and amounts):
        financial: list[FinancialDetail] = []
        for amount, currency, source in amounts[:3]:
            financial.append(
                FinancialDetail(
                    amount=amount,
                    currency=currency,
                    description=source[:200],
                    due_date=deadlines[0].date_iso if deadlines else None,
                    due_text=deadlines[0].date_text if deadlines else None,
                    obligation=bool(due_context) and not bool(refund),
                    confidence=0.6,
                )
            )
        category = "education" if education else "financial"
        importance = "high" if due_context else "medium"
        return Classification(
            primary_category=category,
            tags=list(dict.fromkeys(["financial", *(["education"] if education else [])])),
            importance=importance,
            requires_attention=True,
            requires_action=bool(due_context),
            confidence=0.65 if due_context else 0.55,
            summary=f"Payment/refund notice: {subject[:200]}",
            reasoning="Deterministic payment-due or refund keyword match.",
            action_items=find_action_items(body, deadlines) if due_context else [],
            deadlines=deadlines,
            financial_details=financial,
            reference_numbers=_reference_numbers(text),
            validation_warnings=warnings,
        )

    if deadlines:
        category = (
            "education"
            if education
            else "employment"
            if EMPLOYMENT_PATTERNS.search(text)
            else "deadline"
        )
        return Classification(
            primary_category=category,
            tags=["deadline"],
            importance="high",
            requires_attention=True,
            requires_action=True,
            confidence=0.62,
            summary=f"Action with a stated deadline: {subject[:200]}",
            reasoning="Deadline language plus an explicit date.",
            action_items=find_action_items(body, deadlines),
            deadlines=deadlines,
            reference_numbers=_reference_numbers(text),
            validation_warnings=warnings,
        )

    if education:
        return Classification(
            primary_category="education",
            tags=["education"],
            importance="medium",
            requires_attention=True,
            requires_action=False,
            confidence=0.5,
            summary=f"Education-related message: {subject[:200]}",
            reasoning="Education keyword match; no explicit action detected.",
            validation_warnings=warnings,
        )

    if EMPLOYMENT_PATTERNS.search(text):
        return Classification(
            primary_category="employment",
            tags=["employment"],
            importance="medium",
            requires_attention=True,
            requires_action=bool(re.search(r"\b(interview|respond|schedule|offer)\b", text, re.I)),
            confidence=0.55,
            summary=f"Employment-related message: {subject[:200]}",
            reasoning="Employment keyword match.",
            action_items=find_action_items(body, deadlines),
            validation_warnings=warnings,
        )

    if TRAVEL_PATTERNS.search(text):
        disruption = bool(TRAVEL_DISRUPTION.search(text))
        return Classification(
            primary_category="travel",
            tags=["travel"],
            importance="high" if disruption else "low",
            requires_attention=disruption,
            requires_action=disruption,
            confidence=0.6 if disruption else 0.5,
            summary=f"Travel message: {subject[:200]}",
            reasoning="Travel keyword match.",
            action_items=find_action_items(body, deadlines) if disruption else [],
            deadlines=deadlines,
            validation_warnings=warnings,
        )

    if RECEIPT_PATTERNS.search(text):
        return Classification(
            primary_category="financial",
            tags=["financial"],
            importance="low",
            requires_attention=False,
            requires_action=False,
            confidence=0.65,
            summary=f"Receipt or order confirmation: {subject[:200]}",
            reasoning="Receipt/order language; informational only.",
            financial_details=[
                FinancialDetail(
                    amount=amount,
                    currency=currency,
                    description=source[:200],
                    obligation=False,
                    confidence=0.5,
                )
                for amount, currency, source in amounts[:3]
            ],
            reference_numbers=_reference_numbers(text),
            validation_warnings=warnings,
        )

    if NOTIFICATION_PATTERNS.search(text):
        return Classification(
            primary_category="notification",
            tags=["notification"],
            importance="low",
            requires_attention=False,
            requires_action=False,
            confidence=0.6,
            summary=f"Routine notification: {subject[:200]}",
            reasoning="Routine shipment/appointment notification.",
            validation_warnings=warnings,
        )

    if (
        parsed.sender
        and not AUTOMATED_SENDER.match(parsed.sender)
        and bulk == 0
        and (PERSONAL_LANGUAGE.search(body) or len(body) > 60)
    ):
        asks = "?" in body and not re.search(r"\b(unsubscribe|no[- ]reply)\b", body, re.I)
        return Classification(
            primary_category="personal_important",
            tags=["personal_important"],
            importance="medium",
            requires_attention=True,
            requires_action=asks,
            confidence=0.46,
            summary=f"Personal correspondence: {subject[:200]}",
            reasoning="Direct sender with conversational content; heuristic confidence is low.",
            action_items=find_action_items(body, deadlines) if asks else [],
            deadlines=deadlines,
            people=[parsed.sender_name] if parsed.sender_name else [],
            validation_warnings=warnings,
        )

    return Classification(
        primary_category="uncertain",
        tags=["uncertain"],
        importance="low",
        requires_attention=False,
        requires_action=False,
        confidence=0.25,
        summary=f"Uncertain classification: {subject[:200] or '(no subject)'}",
        reasoning="No deterministic rule matched; human review recommended.",
        deadlines=deadlines,
        reference_numbers=_reference_numbers(text),
        validation_warnings=warnings,
    )
