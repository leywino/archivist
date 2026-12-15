from __future__ import annotations

from pathlib import Path

from archivist.gmail import enrich_attachment_ids, html_to_text, normalize_text, parse_message

FIXTURES = Path(__file__).parent / "fixtures"


def parse_fixture(name: str, message_id: str = "fixture-1"):
    raw = (FIXTURES / name).read_bytes()
    return parse_message(
        raw,
        gmail_message_id=message_id,
        gmail_thread_id="thread-1",
        label_ids=["INBOX"],
        internal_date_ms=1_766_000_000_000,
        snippet="fixture snippet",
    )


def test_multipart_invoice_headers_and_bodies() -> None:
    parsed = parse_fixture("important_invoice.eml")
    assert parsed.subject == "Tuition invoice INV-2026-88 due 20 December 2026"
    assert parsed.sender == "bursar@example.edu"
    assert parsed.sender_name == "Bursar Office"
    assert parsed.recipients == ["student@example.org"]
    assert parsed.date is not None and parsed.date.year == 2026
    assert "1,250.00 USD" in parsed.body_text
    assert "<html>" in parsed.body_html
    assert parsed.attachments == []
    assert parsed.message_id_header == "<invoice-88@example.edu>"
    assert parsed.body_hash


def test_newsletter_preserves_list_headers() -> None:
    parsed = parse_fixture("newsletter.eml")
    assert parsed.headers["List-Unsubscribe"].startswith("<https://example.com")
    assert parsed.headers["Precedence"] == "bulk"
    assert "50% off" in parsed.body_text


def test_html_only_message_derives_plain_text_and_attachment_metadata() -> None:
    parsed = parse_fixture("html_only.eml")
    assert parsed.subject == "Résumé review"
    assert "review the attached résumé" in parsed.body_text
    assert "alert(" not in parsed.body_text
    assert ".x{color:red}" not in parsed.body_text
    assert len(parsed.attachments) == 1
    attachment = parsed.attachments[0]
    assert attachment.filename == "photo.png"
    assert attachment.mime_type == "image/png"
    assert attachment.inline is True
    assert attachment.size and attachment.size > 0


def test_attachment_metadata_for_mixed_message() -> None:
    parsed = parse_fixture("attachment.eml")
    assert len(parsed.attachments) == 1
    attachment = parsed.attachments[0]
    assert attachment.filename == "statement.pdf"
    assert attachment.mime_type == "application/pdf"
    assert attachment.disposition == "attachment"
    assert attachment.size and attachment.size > 0


def test_malformed_message_parses_gracefully() -> None:
    parsed = parse_fixture("malformed.eml")
    assert parsed.subject == ""
    assert parsed.sender == "someone@example.org"
    assert "no subject" in parsed.body_text
    # Invalid Date header falls back to Gmail's internal timestamp.
    assert parsed.date is not None
    assert any("invalid Date header" in defect for defect in parsed.defects)


def test_normalize_text_and_html() -> None:
    assert html_to_text("<p>Hello<br>world</p><script>x()</script>") == "Hello\nworld"
    assert normalize_text("a  b\n\n\n\nc") == "a b\n\nc"


def test_enrich_attachment_ids_uses_full_payload() -> None:
    parsed = parse_fixture("attachment.eml")
    payload = {
        "parts": [
            {
                "mimeType": "application/pdf",
                "filename": "statement.pdf",
                "body": {"attachmentId": "ATTACH123", "size": 999},
            }
        ]
    }
    enrich_attachment_ids(parsed, payload)
    assert parsed.attachments[0].attachment_id == "ATTACH123"
    assert parsed.attachments[0].size == 999


def test_body_hash_is_stable_and_content_sensitive() -> None:
    first = parse_fixture("important_invoice.eml", "same-id")
    second = parse_fixture("important_invoice.eml", "same-id")
    third = parse_fixture("newsletter.eml", "same-id")
    assert first.body_hash == second.body_hash
    assert first.body_hash != third.body_hash
