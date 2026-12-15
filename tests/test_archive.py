from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from archivist.archive import archive_email, read_metadata, safe_filename
from archivist.errors import ArchiveError
from tests.conftest import parsed_email


def test_archive_writes_body_and_metadata(config) -> None:
    parsed = parsed_email(body="Hello archive", body_html="<p>Hello archive</p>")
    result = archive_email(config.archive_dir, parsed)
    directory = Path(result.directory)
    assert (directory / "body.txt").read_text(encoding="utf-8") == "Hello archive"
    assert (directory / "body.html").exists()
    assert not (directory / "original.eml").exists()
    metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["gmail_message_id"] == parsed.gmail_message_id
    assert metadata["body_hash"] == result.body_hash
    assert stat.S_IMODE((directory / "body.txt").stat().st_mode) == 0o600
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(directory.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(directory.parent.parent.stat().st_mode) == 0o700


def test_raw_archiving_is_opt_in(config) -> None:
    parsed = parsed_email()
    parsed.raw_bytes = b"From: a@example.org\nSubject: raw\n\nbody\n"
    result = archive_email(config.archive_dir, parsed, raw_enabled=True)
    assert result.raw_archived is True
    assert (Path(result.directory) / "original.eml").read_bytes() == parsed.raw_bytes


def test_reprocessing_same_message_is_safe(config) -> None:
    parsed = parsed_email()
    first = archive_email(config.archive_dir, parsed)
    second = archive_email(config.archive_dir, parsed)
    assert first.directory == second.directory
    assert read_metadata(config.archive_dir, parsed.gmail_message_id) is not None


def test_archive_identity_conflict_is_rejected(config) -> None:
    parsed = parsed_email("msg-conflict")
    directory = archive_email(config.archive_dir, parsed).directory
    metadata_path = Path(directory) / "metadata.json"
    payload = json.loads(metadata_path.read_text())
    payload["gmail_message_id"] = "different-id"
    metadata_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ArchiveError):
        archive_email(config.archive_dir, parsed)


def test_path_traversal_message_id_is_rejected(config) -> None:
    parsed = parsed_email("../../etc/passwd")
    with pytest.raises(ArchiveError):
        archive_email(config.archive_dir, parsed)


def test_safe_filename_strips_paths_and_control_characters() -> None:
    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename("..") == "attachment"
    assert "/" not in safe_filename("a/b/c.pdf")
    assert safe_filename("invoice\x00.pdf") == "invoice_.pdf"


def test_attachment_download_is_opt_in_and_safe(config) -> None:
    parsed = parsed_email()
    parsed.attachments = []
    from archivist.models import AttachmentMeta

    parsed.attachments = [
        AttachmentMeta(
            part_id="2",
            filename="../../evil name.pdf",
            mime_type="application/pdf",
            size=16,
            attachment_id="ATTACH-1",
            disposition="attachment",
        )
    ]
    result = archive_email(
        config.archive_dir,
        parsed,
        attachments_enabled=True,
        attachment_fetcher=lambda attachment_id: b"downloaded-bytes",
    )
    assert result.attachments_downloaded == 1
    files = list((Path(result.directory) / "attachments").iterdir())
    assert len(files) == 1
    assert files[0].name == "00-evil name.pdf"
    assert files[0].read_bytes() == b"downloaded-bytes"
    assert Path(files[0]).resolve().is_relative_to(config.archive_dir.resolve())


def test_stale_html_is_removed(config) -> None:
    parsed = parsed_email(body_html="<p>first</p>")
    result = archive_email(config.archive_dir, parsed)
    parsed.body_html = ""
    archive_email(config.archive_dir, parsed)
    assert not (Path(result.directory) / "body.html").exists()
