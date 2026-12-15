"""Durable local archive of processed email.

Layout::

    <archive_root>/YYYY/MM/<gmail_message_id>/
        metadata.json
        body.txt
        body.html
        original.eml        (only when raw archiving is enabled)
        attachments/        (only when attachment downloading is enabled)

Full bodies live here; PocketBase stores a bounded searchable excerpt plus a
reference to this directory. Writes are atomic and directories/files are
owner-only. Archive data must never live inside a Git-tracked source tree.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import ArchiveError
from .logging_setup import get_logger
from .models import ParsedEmail, iso_or_none

log = get_logger("archive")

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_UNSAFE_FILENAME = re.compile(r"[^\w.\- ()\[\]]+", re.UNICODE)
_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024


@dataclass
class ArchiveResult:
    directory: Path
    relative_path: str
    raw_archived: bool
    attachments_downloaded: int
    body_hash: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "directory": str(self.directory),
            "relative_path": self.relative_path,
            "raw_archived": self.raw_archived,
            "attachments_downloaded": self.attachments_downloaded,
            "body_hash": self.body_hash,
        }


def safe_message_dir_name(message_id: str) -> str:
    if not _SAFE_ID.fullmatch(message_id or ""):
        raise ArchiveError("refusing unsafe Gmail message ID for archive path")
    return message_id


def safe_filename(name: str, fallback: str = "attachment") -> str:
    """Reduce an attachment filename to a safe basename."""
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    base = _UNSAFE_FILENAME.sub("_", base).lstrip(".")
    base = base[:120] or fallback
    if base in {".", ".."}:
        base = fallback
    return base


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write(path, text.encode("utf-8", "replace"))


def archive_directory(root: Path, parsed: ParsedEmail) -> Path:
    moment = parsed.date or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    name = safe_message_dir_name(parsed.gmail_message_id)
    directory = root / f"{moment.year:04d}" / f"{moment.month:02d}" / name
    resolved = directory.resolve()
    if root.resolve() not in resolved.parents and resolved != root.resolve():
        raise ArchiveError("archive path escaped the configured root")
    return directory


def _metadata(parsed: ParsedEmail, *, body_hash: str, raw_archived: bool) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "gmail_message_id": parsed.gmail_message_id,
        "gmail_thread_id": parsed.gmail_thread_id,
        "label_ids": parsed.label_ids,
        "history_id": parsed.history_id,
        "subject": parsed.subject,
        "sender": parsed.sender,
        "sender_name": parsed.sender_name,
        "recipients": parsed.recipients,
        "cc": parsed.cc,
        "bcc": parsed.bcc,
        "reply_to": parsed.reply_to,
        "date": iso_or_none(parsed.date),
        "date_header": parsed.date_header,
        "message_id_header": parsed.message_id_header,
        "in_reply_to": parsed.in_reply_to,
        "references": parsed.references,
        "snippet": parsed.snippet,
        "size_estimate": parsed.size_estimate,
        "body_hash": body_hash,
        "body_text_chars": len(parsed.body_text),
        "body_html_chars": len(parsed.body_html),
        "attachments": [a.to_dict() for a in parsed.attachments],
        "headers": parsed.headers,
        "defects": parsed.defects,
        "raw_archived": raw_archived,
        "archived_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def archive_email(
    root: Path,
    parsed: ParsedEmail,
    *,
    raw_enabled: bool = False,
    attachments_enabled: bool = False,
    attachment_fetcher: Callable[[str], bytes] | None = None,
) -> ArchiveResult:
    """Persist one message, returning its directory and integrity metadata.

    Re-processing the same Gmail message overwrites the same verified entry.
    A differing raw payload is preserved under a timestamped backup name rather
    than silently discarded.
    """
    directory = archive_directory(root, parsed)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    # `parents=True` applies the mode only to the leaf; force the whole
    # year/month chain private so message IDs are not world-readable.
    for private in (root, directory.parent.parent, directory.parent, directory):
        try:
            private.mkdir(parents=True, exist_ok=True, mode=0o700)
            private.chmod(0o700)
        except OSError:
            pass

    metadata_path = directory / "metadata.json"
    identity: str | None = None
    if metadata_path.exists():
        try:
            existing = json.loads(metadata_path.read_text(encoding="utf-8"))
            identity = existing.get("gmail_message_id")
        except (OSError, ValueError):
            identity = None
        if identity and identity != parsed.gmail_message_id:
            raise ArchiveError(
                f"archive identity conflict at {directory}: expected {identity!r}, "
                f"got {parsed.gmail_message_id!r}"
            )

    body_hash = parsed.body_hash
    _atomic_write_text(directory / "body.txt", parsed.body_text)
    if parsed.body_html:
        _atomic_write_text(directory / "body.html", parsed.body_html)
    elif (directory / "body.html").exists():
        # Do not leave a stale HTML body from an earlier version.
        (directory / "body.html").unlink(missing_ok=True)

    raw_archived = False
    if raw_enabled and parsed.raw_bytes:
        raw_path = directory / "original.eml"
        if raw_path.exists():
            previous_hash = None
            try:
                previous_hash = json.loads(metadata_path.read_text(encoding="utf-8")).get("body_hash")
            except (OSError, ValueError):
                pass
            if previous_hash and previous_hash != body_hash:
                backup = directory / f"original.{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.eml"
                os.replace(raw_path, backup)
                log.warning("message %s raw content changed; previous copy kept", parsed.gmail_message_id)
        _atomic_write(directory / "original.eml", parsed.raw_bytes)
        raw_archived = True

    downloaded = 0
    if attachments_enabled and attachment_fetcher and parsed.attachments:
        attachment_dir = directory / "attachments"
        attachment_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        for index, attachment in enumerate(parsed.attachments):
            if not attachment.attachment_id:
                continue
            if attachment.size is not None and attachment.size > _MAX_ATTACHMENT_BYTES:
                log.warning(
                    "message %s attachment %s exceeds size limit; metadata only",
                    parsed.gmail_message_id,
                    index,
                )
                continue
            try:
                data = attachment_fetcher(attachment.attachment_id)
            except Exception as exc:
                log.warning(
                    "message %s attachment %s download failed: %s",
                    parsed.gmail_message_id,
                    index,
                    type(exc).__name__,
                )
                continue
            if len(data) > _MAX_ATTACHMENT_BYTES:
                continue
            filename = safe_filename(attachment.filename, fallback=f"attachment-{index}")
            target = attachment_dir / f"{index:02d}-{filename}"
            if attachment_dir.resolve() not in target.resolve().parents:
                raise ArchiveError("attachment path escaped the archive directory")
            _atomic_write(target, data)
            downloaded += 1

    _atomic_write_text(
        metadata_path,
        json.dumps(
            _metadata(parsed, body_hash=body_hash, raw_archived=raw_archived),
            indent=2,
            ensure_ascii=False,
        ),
    )
    relative = directory.relative_to(root).as_posix()
    log.debug("archived message %s at %s", parsed.gmail_message_id, relative)
    return ArchiveResult(directory, relative, raw_archived, downloaded, body_hash)


def read_metadata(root: Path, gmail_message_id: str) -> dict[str, Any] | None:
    """Locate an archived message without scanning the whole archive by path guess."""
    safe_message_dir_name(gmail_message_id)
    for month_dir in sorted(root.glob("*/*"), reverse=True):
        candidate = month_dir / gmail_message_id / "metadata.json"
        if candidate.is_file():
            try:
                return json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
    return None
