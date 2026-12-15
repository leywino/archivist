"""Gmail authentication, retrieval and MIME parsing.

The client is read-only by default. It fetches the raw RFC 822 message so the
local archive can preserve the original bytes, and parses MIME structures
defensively: malformed parts become recorded defects, never exceptions that
abort a sync run.

Attachment content is never downloaded here. Gmail attachment IDs and MIME
metadata are preserved; downloading is a separate, opt-in archive feature.
"""

from __future__ import annotations

import base64
import binascii
import html
import os
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.header import decode_header
from email.message import Message
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any

from .config import Config
from .errors import GmailError
from .logging_setup import get_logger
from .models import AttachmentMeta, ParsedEmail

try:  # imported lazily inside the client so parsing tests need no Google libs
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
except ImportError:  # pragma: no cover - dependencies are declared
    Request = Credentials = InstalledAppFlow = build = None  # type: ignore[assignment]

log = get_logger("gmail")

_MAX_BODY_BYTES = 2_000_000
_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "div", "dl", "dt", "dd",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4",
    "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section",
    "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
}


def _decode_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        parts: list[str] = []
        for chunk, charset in decode_header(value):
            if isinstance(chunk, bytes):
                parts.append(chunk.decode(charset or "utf-8", errors="replace"))
            else:
                parts.append(chunk)
        return "".join(parts).strip()
    except Exception:  # malformed encoded-words must not abort parsing
        return str(value).strip()


def _decode_bytes(data: bytes, charset: str | None) -> str:
    for candidate in filter(None, (charset, "utf-8", "cp1252", "latin-1")):
        try:
            return data.decode(candidate)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


class _TextExtractor(HTMLParser):
    """Small, dependency-free HTML-to-text converter."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "head"}:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self._chunks.append("\n")
        elif tag == "a":
            # Keep link targets out of the text; classification needs prose.
            pass

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "head"} and self._skip:
            self._skip -= 1
        elif tag in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._chunks.append(data)

    def text(self) -> str:
        return normalize_text("".join(self._chunks))


def normalize_text(value: str) -> str:
    """Collapse HTML-ish whitespace into readable plain text."""
    value = value.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    value = "\n".join(re.sub(r"[ \t\f\v]+", " ", line).strip() for line in value.split("\n"))
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def html_to_text(value: str) -> str:
    if not value:
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(value)
        parser.close()
        return parser.text()
    except Exception:
        # Fall back to a crude tag strip on pathological markup.
        return normalize_text(html.unescape(re.sub(r"<[^>]+>", " ", value)))


def _message_body_text(message: Message) -> tuple[str, str, list[str]]:
    """Return (plain_text, html, defects) without touching attachments."""
    plain: list[str] = []
    html_parts: list[str] = []
    defects: list[str] = []

    for part in message.walk():
        if part.is_multipart():
            continue
        try:
            content_type = part.get_content_type().lower()
            disposition = (part.get_content_disposition() or "").lower()
            filename = _decode_header(part.get_filename())
            if disposition == "attachment" or filename:
                continue
            if content_type not in {"text/plain", "text/html"}:
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                payload = str(part.get_payload() or "").encode("utf-8", "replace")
            if len(payload) > _MAX_BODY_BYTES:
                payload = payload[:_MAX_BODY_BYTES]
                defects.append(f"body truncated at {_MAX_BODY_BYTES} bytes")
            decoded = _decode_bytes(payload, part.get_content_charset())
            if content_type == "text/plain":
                plain.append(decoded)
            else:
                html_parts.append(decoded)
        except Exception as exc:  # a broken part is data, not a fatal error
            defects.append(f"part parse error: {type(exc).__name__}")

        for defect in getattr(part, "defects", []) or []:
            defects.append(f"mime defect: {type(defect).__name__}")

    joined_html = "\n".join(html_parts)[:_MAX_BODY_BYTES]
    text = normalize_text("\n\n".join(plain))
    if not text and joined_html:
        text = html_to_text(joined_html)
    return text, joined_html, defects


def _attachments_from_message(message: Message) -> list[AttachmentMeta]:
    attachments: list[AttachmentMeta] = []
    index = 0
    for part in message.walk():
        if part.is_multipart():
            continue
        index += 1
        try:
            disposition = (part.get_content_disposition() or "").lower()
            filename = _decode_header(part.get_filename())
            content_type = part.get_content_type().lower()
            if not filename and disposition != "attachment":
                continue
            payload = part.get_payload(decode=True)
            attachments.append(
                AttachmentMeta(
                    part_id=str(index),
                    filename=filename or f"attachment-{index}",
                    mime_type=content_type,
                    size=len(payload) if payload is not None else None,
                    attachment_id=None,
                    disposition=disposition or "attachment",
                    inline=disposition == "inline",
                )
            )
        except Exception:
            continue
    return attachments


def parse_message(
    raw: bytes,
    *,
    gmail_message_id: str,
    gmail_thread_id: str = "",
    label_ids: list[str] | None = None,
    internal_date_ms: int | None = None,
    snippet: str = "",
    size_estimate: int | None = None,
    history_id: str | None = None,
) -> ParsedEmail:
    """Parse a raw RFC 822 message into a :class:`ParsedEmail`."""
    parser = BytesParser(policy=policy.default)
    try:
        message = parser.parsebytes(raw)
    except Exception as exc:
        raise GmailError(f"could not parse raw message: {type(exc).__name__}") from exc

    header = lambda name: _decode_header(message.get(name))  # noqa: E731
    subject = header("Subject")
    sender_raw = header("From")
    addresses = getaddresses([sender_raw])
    sender = ""
    sender_name = ""
    for name, addr in addresses:
        if addr:
            sender = addr.strip().lower()
            sender_name = name.strip()
            break
    recipients = sorted({addr.lower() for _, addr in getaddresses([header("To")]) if addr})
    cc = sorted({addr.lower() for _, addr in getaddresses([header("Cc")]) if addr})
    bcc = sorted({addr.lower() for _, addr in getaddresses([header("Bcc")]) if addr})

    date_header = header("Date")
    defects: list[str] = []
    received: datetime | None = None
    if date_header:
        try:
            received = parsedate_to_datetime(date_header)
            if received and received.tzinfo is None:
                received = received.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError, OverflowError):
            received = None
    if received is None and date_header:
        defects.append("invalid Date header; used Gmail internal timestamp")
    if received is None and internal_date_ms:
        received = datetime.fromtimestamp(internal_date_ms / 1000, tz=timezone.utc)

    body_text, body_html, body_defects = _message_body_text(message)
    defects.extend(body_defects)
    defects.extend(f"message defect: {type(d).__name__}" for d in (message.defects or []))

    headers: dict[str, str] = {}
    for key, value in message.items():
        decoded = _decode_header(str(value))
        if key in headers:
            headers[key] = f"{headers[key]}, {decoded}"
        else:
            headers[key] = decoded

    return ParsedEmail(
        gmail_message_id=gmail_message_id,
        gmail_thread_id=gmail_thread_id,
        label_ids=list(label_ids or []),
        internal_date=received,
        snippet=snippet or "",
        size_estimate=size_estimate,
        history_id=history_id,
        subject=subject,
        sender=sender,
        sender_name=sender_name,
        recipients=recipients,
        cc=cc,
        bcc=bcc,
        reply_to=header("Reply-To"),
        date=received,
        date_header=date_header,
        message_id_header=header("Message-ID"),
        in_reply_to=header("In-Reply-To"),
        references=header("References"),
        body_text=body_text,
        body_html=body_html,
        attachments=_attachments_from_message(message),
        headers=headers,
        defects=defects,
        raw_bytes=raw,
    )


def enrich_attachment_ids(parsed: ParsedEmail, gmail_payload: dict[str, Any] | None) -> None:
    """Attach Gmail ``attachmentId`` values from a ``format=full`` payload.

    Raw messages do not carry Gmail's attachment IDs. Match parts by filename
    and order; leave IDs null rather than guessing when names are ambiguous.
    """
    if not gmail_payload:
        return
    parts: list[dict[str, Any]] = []

    def walk(node: dict[str, Any]) -> None:
        if not isinstance(node, dict):
            return
        children = node.get("parts")
        if children:
            for child in children:
                walk(child)
            return
        filename = _decode_header(node.get("filename") or "")
        body = node.get("body") or {}
        if filename or body.get("attachmentId"):
            parts.append(
                {
                    "filename": filename,
                    "attachment_id": body.get("attachmentId"),
                    "size": body.get("size"),
                    "mime_type": node.get("mimeType"),
                }
            )

    walk(gmail_payload)
    for attachment in parsed.attachments:
        for index, candidate in enumerate(parts):
            if candidate["filename"] == attachment.filename:
                attachment.attachment_id = candidate["attachment_id"]
                if isinstance(candidate["size"], int) and candidate["size"] > 0:
                    attachment.size = candidate["size"]
                parts.pop(index)
                break


def _b64url(data: str) -> bytes:
    padded = data + "=" * (-len(data) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise GmailError("Gmail returned an undecodable raw message") from exc


@dataclass
class MessagePage:
    message_ids: list[str]
    next_page_token: str | None = None


class GmailClient:
    """Thin Gmail API client with injectable service for tests."""

    def __init__(self, config: Config, service: Any | None = None):
        self.config = config
        self._service = service
        self._creds: Any | None = None

    # ── authentication ──────────────────────────────────────────────────────

    def _load_credentials(self) -> Any:
        if self._creds is not None:
            return self._creds
        if Credentials is None:  # pragma: no cover
            raise GmailError("Google API libraries are not installed")
        token_path = self.config.gmail_token
        if not token_path.exists():
            raise GmailError(
                f"Gmail token missing at {token_path}. Authenticate with "
                "`python -m archivist gmail auth` (SSH users: forward the callback port), "
                "or copy a valid token.json from an authenticated machine."
            )
        try:
            creds = Credentials.from_authorized_user_file(str(token_path), list(self.config.gmail_scopes))
        except Exception as exc:
            raise GmailError(f"Gmail token at {token_path} is unreadable: {type(exc).__name__}") from exc
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                except Exception as exc:
                    raise GmailError(
                        "Gmail token refresh failed; re-run `python -m archivist gmail auth`"
                    ) from exc
                self._save_token(creds)
            else:
                raise GmailError(
                    "Gmail credentials are invalid and cannot be refreshed; re-run "
                    "`python -m archivist gmail auth`"
                )
        self._creds = creds
        return creds

    def _save_token(self, creds: Any) -> None:
        """Atomically persist a refreshed token with owner-only permissions."""
        path = self.config.gmail_token
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".token-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(creds.to_json())
            os.chmod(temp_name, 0o600)
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def authorize_interactive(self, port: int = 0) -> str:
        """Run the installed-app OAuth flow and save the token."""
        if InstalledAppFlow is None:  # pragma: no cover
            raise GmailError("google-auth-oauthlib is not installed")
        if not self.config.gmail_credentials.exists():
            raise GmailError(
                f"OAuth client secret missing at {self.config.gmail_credentials}. "
                "Create a Desktop OAuth client in Google Cloud Console and save it there."
            )
        flow = InstalledAppFlow.from_client_secrets_file(
            str(self.config.gmail_credentials), list(self.config.gmail_scopes)
        )
        creds = flow.run_local_server(port=port, open_browser=False)
        self._save_token(creds)
        self._creds = creds
        return str(self.config.gmail_token)

    def service(self) -> Any:
        if self._service is None:
            if build is None:  # pragma: no cover
                raise GmailError("Google API libraries are not installed")
            self._service = build(
                "gmail", "v1", credentials=self._load_credentials(), cache_discovery=False
            )
        return self._service

    # ── API ─────────────────────────────────────────────────────────────────

    def profile(self) -> dict[str, Any]:
        try:
            return self.service().users().getProfile(userId="me").execute()
        except Exception as exc:
            raise GmailError(f"Gmail profile request failed: {type(exc).__name__}") from exc

    def list_message_ids(
        self, query: str | None = None, *, limit: int | None = None, page_size: int = 100
    ) -> Iterator[str]:
        """Yield message IDs newest-first, following pagination correctly."""
        token: str | None = None
        seen = 0
        while True:
            params: dict[str, Any] = {
                "userId": "me",
                "maxResults": min(page_size, 500),
                "labelIds": ["INBOX"],
            }
            if query:
                params["q"] = query
            if token:
                params["pageToken"] = token
            try:
                response = self.service().users().messages().list(**params).execute()
            except Exception as exc:
                raise GmailError(f"Gmail message list failed: {type(exc).__name__}") from exc
            for item in response.get("messages", []) or []:
                message_id = item.get("id")
                if not message_id:
                    continue
                yield message_id
                seen += 1
                if limit is not None and seen >= limit:
                    return
            token = response.get("nextPageToken")
            if not token:
                return

    def list_ids_page(
        self, query: str = "", *, page_token: str | None = None, page_size: int = 100
    ) -> MessagePage:
        """Fetch exactly one page of message IDs for cursor-based backfill."""
        params: dict[str, Any] = {
            "userId": "me",
            "maxResults": min(page_size, 500),
            "labelIds": ["INBOX"],
        }
        if query:
            params["q"] = query
        if page_token:
            params["pageToken"] = page_token
        try:
            response = self.service().users().messages().list(**params).execute()
        except Exception as exc:
            raise GmailError(f"Gmail message list failed: {type(exc).__name__}") from exc
        ids = [item["id"] for item in response.get("messages", []) or [] if item.get("id")]
        return MessagePage(ids, response.get("nextPageToken"))

    def download_attachment(self, message_id: str, attachment_id: str) -> bytes:
        """Download one attachment (only when archiving is explicitly enabled)."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", message_id or ""):
            raise GmailError("refusing to fetch an attachment for a malformed message ID")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,400}", attachment_id or ""):
            raise GmailError("refusing malformed attachment ID")
        try:
            resource = (
                self.service()
                .users()
                .messages()
                .attachments()
                .get(userId="me", messageId=message_id, id=attachment_id)
                .execute()
            )
        except Exception as exc:
            raise GmailError(f"attachment download failed: {type(exc).__name__}") from exc
        data = resource.get("data")
        if not data:
            raise GmailError("attachment response contained no data")
        return _b64url(data)

    def history_since(
        self, start_history_id: str
    ) -> tuple[list[str], str | None, bool]:
        """Return (added message IDs, new history ID, expired flag)."""
        message_ids: list[str] = []
        latest: str | None = None
        token: str | None = None
        while True:
            params: dict[str, Any] = {
                "userId": "me",
                "startHistoryId": start_history_id,
                "historyTypes": ["messageAdded"],
                "labelId": "INBOX",
            }
            if token:
                params["pageToken"] = token
            try:
                response = self.service().users().history().list(**params).execute()
            except Exception as exc:
                status = getattr(exc, "resp", None)
                code = getattr(status, "status", None)
                if str(code) == "404" or "404" in str(exc):
                    return [], None, True
                raise GmailError(f"Gmail history request failed: {type(exc).__name__}") from exc
            latest = str(response.get("historyId") or latest or "") or None
            for record in response.get("history", []) or []:
                for added in record.get("messagesAdded", []) or []:
                    message = added.get("message") or {}
                    if message.get("id"):
                        message_ids.append(message["id"])
            token = response.get("nextPageToken")
            if not token:
                break
        # De-duplicate while preserving order.
        return list(dict.fromkeys(message_ids)), latest, False

    def fetch_message(self, message_id: str) -> ParsedEmail:
        """Fetch one message as raw bytes, parse it, and enrich attachment IDs."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", message_id or ""):
            raise GmailError("refusing to fetch a malformed Gmail message ID")
        try:
            resource = (
                self.service()
                .users()
                .messages()
                .get(userId="me", id=message_id, format="raw")
                .execute()
            )
        except Exception as exc:
            raise GmailError(f"Gmail message fetch failed for {message_id}: {type(exc).__name__}") from exc

        raw_b64 = resource.get("raw")
        if not raw_b64:
            raise GmailError(f"Gmail returned no raw body for {message_id}")
        parsed = parse_message(
            _b64url(raw_b64),
            gmail_message_id=resource.get("id") or message_id,
            gmail_thread_id=resource.get("threadId") or "",
            label_ids=list(resource.get("labelIds") or []),
            internal_date_ms=int(resource["internalDate"]) if resource.get("internalDate") else None,
            snippet=resource.get("snippet") or "",
            size_estimate=resource.get("sizeEstimate"),
            history_id=str(resource.get("historyId")) if resource.get("historyId") else None,
        )
        if parsed.attachments:
            try:
                full = (
                    self.service()
                    .users()
                    .messages()
                    .get(userId="me", id=message_id, format="full")
                    .execute()
                )
                enrich_attachment_ids(parsed, full.get("payload"))
            except Exception as exc:
                parsed.defects.append(f"attachment metadata enrichment failed: {type(exc).__name__}")
        return parsed

    def test_parse(self, message_id: str) -> dict[str, Any]:
        parsed = self.fetch_message(message_id)
        return {
            "gmail_message_id": parsed.gmail_message_id,
            "thread_id": parsed.gmail_thread_id,
            "subject": parsed.subject,
            "sender": parsed.sender,
            "received_at": parsed.date.isoformat() if parsed.date else None,
            "body_text_chars": len(parsed.body_text),
            "body_html_chars": len(parsed.body_html),
            "attachments": len(parsed.attachments),
            "defects": parsed.defects,
        }


def load_client(config: Config, service: Any | None = None) -> GmailClient:
    return GmailClient(config, service=service)
