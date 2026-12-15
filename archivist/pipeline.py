"""Synchronization and processing pipeline.

Message lifecycle::

    discovered → fetched → classified → persisted | needs_review
                         ↘ failed / retry_pending

Every message is isolated: one failure is recorded and the run continues.
Persistence is idempotent on ``gmail_message_id``; reprocessing updates the same
record. Classification runs only after the message and its archive copy exist,
and the record is marked persisted last.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any

from . import CLASSIFICATION_VERSION
from .archive import archive_email
from .attention import plan_attention_items
from .config import Config
from .eligibility import (
    ARCHIVE_ONLY,
    REVIEW_REQUIRED,
    EligibilityDecision,
    eligibility_classification,
    evaluate_eligibility,
)
from .errors import ArchivistError, GmailError, LLMError, PocketBaseError
from .gmail import GmailClient
from .heuristics import classify_heuristic
from .llm import LLMClient
from .lock import sync_lock
from .logging_setup import get_logger, redact
from .models import (
    Classification,
    ParsedEmail,
    SyncStats,
)
from .pocketbase import (
    ATTENTION,
    EMAILS,
    LOG,
    SYNC_STATE,
    PocketBaseClient,
    email_payload,
    processing_log_payload,
    to_pb_date,
)

log = get_logger("pipeline")


class ProcessingError(ArchivistError):
    """A single message failed; the sync run continues."""


class MessageResult:
    def __init__(
        self,
        message_id: str,
        status: str,
        *,
        classification: Classification | None = None,
        record_id: str = "",
        attention: int = 0,
        duplicate_of: str = "",
        error: str = "",
        skipped: bool = False,
        dry_run: bool = False,
        llm_failure: bool = False,
        eligibility_decision: str = "",
        eligibility_reason: str = "",
    ):
        self.message_id = message_id
        self.status = status
        self.classification = classification
        self.record_id = record_id
        self.attention = attention
        self.duplicate_of = duplicate_of
        self.error = error
        self.skipped = skipped
        self.dry_run = dry_run
        self.llm_failure = llm_failure
        self.eligibility_decision = eligibility_decision
        self.eligibility_reason = eligibility_reason

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "gmail_message_id": self.message_id,
            "status": self.status,
            "record_id": self.record_id,
            "attention_items": self.attention,
            "duplicate_of": self.duplicate_of,
            "error": self.error,
            "skipped": self.skipped,
            "dry_run": self.dry_run,
            "llm_failure": self.llm_failure,
            "eligibility_decision": self.eligibility_decision,
            "eligibility_reason": self.eligibility_reason,
        }
        if self.classification:
            out["classification"] = {
                "primary_category": self.classification.primary_category,
                "importance": self.classification.importance,
                "confidence": self.classification.confidence,
                "needs_review": self.classification.needs_review,
                "provider": self.classification.provider,
                "summary": self.classification.summary,
            }
        return out


class ArchivistService:
    """Coordinates Gmail, classification, archive, and PocketBase."""

    def __init__(
        self,
        config: Config,
        *,
        gmail: GmailClient | None = None,
        pocketbase: PocketBaseClient | None = None,
        llm: LLMClient | None = None,
    ):
        self.config = config
        self.gmail = gmail or GmailClient(config)
        self.pb = pocketbase or PocketBaseClient(config)
        self.llm = llm or LLMClient(config)

    # ── preflight ───────────────────────────────────────────────────────────

    def verify_collections(self) -> None:
        missing = []
        denied = []
        for name in (EMAILS, LOG, SYNC_STATE, ATTENTION):
            if getattr(self.pb, "is_superuser", True):
                if self.pb.get_collection(name) is None:
                    missing.append(name)
                continue
            access = self.pb.collection_record_access(name)
            if access == "missing":
                missing.append(name)
            elif access == "forbidden":
                denied.append(name)
        if missing:
            raise PocketBaseError(
                "missing PocketBase collections: "
                + ", ".join(missing)
                + ". Run `python -m archivist pocketbase setup`.",
                kind="schema",
            )
        if denied:
            raise PocketBaseError(
                "the runtime account cannot access: "
                + ", ".join(denied)
                + ". Check collection API rules.",
                kind="schema",
            )

    # ── classification ──────────────────────────────────────────────────────

    def classify(self, parsed: ParsedEmail) -> tuple[Classification, str]:
        """Classify one message, falling back to heuristics on LLM failure."""
        llm_error = ""
        if not self.config.llm_enabled:
            llm_error = "LLM disabled"
        else:
            try:
                classification = self.llm.classify(parsed)
                classification.finalize(
                    provider="llm",
                    model=getattr(self.llm, "model_used", "") or self.config.llm_model,
                    version=CLASSIFICATION_VERSION,
                    review_threshold=self.config.review_confidence,
                    subject=parsed.subject,
                )
                return classification, ""
            except LLMError as exc:
                llm_error = f"{type(exc).__name__}: {redact(exc, 300)}"
            except Exception as exc:  # defensive: a client bug must not abort the run
                llm_error = f"unexpected {type(exc).__name__}: {redact(exc, 300)}"
            log.warning(
                "LLM classification failed for %s; using heuristics (%s)",
                parsed.gmail_message_id,
                llm_error,
            )

        classification = classify_heuristic(parsed, reason=llm_error or "LLM unavailable")
        classification.finalize(
            provider="heuristic",
            model="rules-v1",
            version=CLASSIFICATION_VERSION,
            review_threshold=self.config.review_confidence,
            subject=parsed.subject,
            warnings=[f"LLM failure: {llm_error}"] if llm_error else [],
        )
        return classification, llm_error

    # ── single message ──────────────────────────────────────────────────────

    def process_message(
        self,
        message_id: str,
        *,
        dry_run: bool = False,
        force: bool = False,
        retry_failed: bool = False,
    ) -> MessageResult:
        started = time.monotonic()
        existing = None
        if not dry_run:
            existing = self.pb.get_email(message_id)
        attempts = int((existing or {}).get("processing_attempts") or 0) + 1

        if existing and not force:
            status = existing.get("processing_status")
            if status in {"persisted", "needs_review", "duplicate"}:
                return MessageResult(message_id, status or "persisted", skipped=True)
            if (
                status in {"failed", "retry_pending"}
                and attempts > self.config.max_processing_attempts
                and not retry_failed
            ):
                return MessageResult(
                    message_id,
                    status,
                    skipped=True,
                    error="retry limit reached; use --retry-failed or --force",
                )

        # Retrieval + MIME parsing.
        try:
            parsed = self.gmail.fetch_message(message_id)
        except GmailError as exc:
            if not dry_run:
                self._record_failure(message_id, str(exc), attempts, existing)
            raise ProcessingError(f"fetch failed: {exc}") from exc

        # Local archive is written before classification so content survives any
        # later failure. Dry runs never touch the filesystem.
        archive_path = ""
        archive_result = None
        if not dry_run:
            try:
                archive_result = archive_email(
                    self.config.archive_dir,
                    parsed,
                    raw_enabled=self.config.archive_raw_email,
                    attachments_enabled=self.config.archive_attachments,
                    attachment_fetcher=lambda attachment_id: self.gmail.download_attachment(
                        message_id, attachment_id
                    ),
                )
                archive_path = archive_result.relative_path
            except Exception as exc:
                if not dry_run:
                    self._record_failure(message_id, str(exc), attempts, existing)
                raise ProcessingError(f"archive failed: {exc}") from exc

        # Duplicate detection by content hash (different messages, same body).
        if existing is None and not dry_run and not force:
            duplicate = self.pb.find_email_by_body_hash(parsed.body_hash, exclude_id=message_id)
            if duplicate:
                payload = email_payload(
                    parsed,
                    archive_path=archive_path,
                    body_store_chars=self.config.body_store_chars,
                    status="duplicate",
                    attempts=attempts,
                    duplicate_of=duplicate.get("id", ""),
                )
                record = self.pb.create_record(EMAILS, payload)
                self._log(
                    message_id,
                    "dedupe",
                    "duplicate",
                    metadata={"duplicate_of": duplicate.get("gmail_message_id", "")},
                )
                return MessageResult(
                    message_id,
                    "duplicate",
                    record_id=record.get("id", ""),
                    duplicate_of=duplicate.get("gmail_message_id", ""),
                )

        # Persist the fetched stage before any LLM call, so an interrupted run is
        # recoverable and retry accounting is durable.
        record_id = (existing or {}).get("id", "")
        if not dry_run:
            try:
                fetched_payload = email_payload(
                    parsed,
                    archive_path=archive_path,
                    body_store_chars=self.config.body_store_chars,
                    status="fetched",
                    attempts=attempts,
                )
                record = self.pb.upsert_email(fetched_payload, existing_id=record_id or None)
                record_id = record.get("id", record_id)
            except PocketBaseError as exc:
                self._write_outbox(message_id, archive_path, str(exc))
                raise ProcessingError(f"could not persist fetched message: {exc}") from exc

        # Eligibility gate runs before any LLM call. Clearly routine automated
        # noise is archived without attention; ambiguous signal conflicts wait
        # for human review. Neither path creates attention items or calls the LLM.
        decision = self._evaluate_eligibility(parsed)
        if not dry_run:
            self._log_eligibility(message_id, decision)
        if decision.decision in {ARCHIVE_ONLY, REVIEW_REQUIRED}:
            return self._process_non_eligible(
                message_id,
                parsed,
                decision,
                dry_run=dry_run,
                record_id=record_id,
                archive_path=archive_path,
                attempts=attempts,
                started=started,
            )

        classification, llm_error = self.classify(parsed)
        if dry_run:
            drafts = plan_attention_items(
                classification,
                message_id,
                source="heuristic" if classification.provider == "heuristic" else "classifier",
            )
            return MessageResult(
                message_id,
                "needs_review" if classification.needs_review else "persisted",
                classification=classification,
                attention=len(drafts),
                dry_run=True,
                llm_failure=bool(llm_error),
                eligibility_decision=decision.decision,
                eligibility_reason=decision.reason,
            )

        # Persist the classified stage, then attention items, then final status.
        try:
            final_status = "needs_review" if classification.needs_review else "persisted"
            classified_payload = email_payload(
                parsed,
                classification,
                archive_path=archive_path,
                body_store_chars=self.config.body_store_chars,
                status="classified",
                attempts=attempts,
                last_error=llm_error,
                eligibility_decision=decision.decision,
                eligibility_reason=decision.reason,
            )
            self.pb.update_record(EMAILS, record_id, classified_payload)
            self._log(
                message_id,
                "classify",
                "classified",
                provider=classification.provider,
                model=classification.model,
                confidence=classification.confidence,
                error_type="llm_unavailable" if llm_error else "",
                error_message=llm_error,
                metadata={"category": classification.primary_category},
            )

            drafts = plan_attention_items(
                classification,
                message_id,
                source="heuristic" if classification.provider == "heuristic" else "classifier",
            )
            attention_count = self._persist_attention(
                record_id, message_id, drafts, classification
            )

            self.pb.update_record(
                EMAILS,
                record_id,
                {
                    "processing_status": final_status,
                    "needs_review": classification.needs_review,
                    "last_error": "",
                    "processing_attempts": attempts,
                },
            )
            self._log(
                message_id,
                "persist",
                final_status,
                provider=classification.provider,
                model=classification.model,
                confidence=classification.confidence,
                duration_ms=int((time.monotonic() - started) * 1000),
                metadata={
                    "category": classification.primary_category,
                    "importance": classification.importance,
                    "attention_items": attention_count,
                    "eligibility_reason": decision.reason,
                },
            )
            return MessageResult(
                message_id,
                final_status,
                classification=classification,
                record_id=record_id,
                attention=attention_count,
                llm_failure=bool(llm_error),
                eligibility_decision=decision.decision,
                eligibility_reason=decision.reason,
            )
        except PocketBaseError as exc:
            self._record_failure(message_id, str(exc), attempts, {"id": record_id})
            raise ProcessingError(f"persistence failed: {exc}") from exc

    def _evaluate_eligibility(self, parsed: ParsedEmail) -> EligibilityDecision:
        try:
            return evaluate_eligibility(parsed, self.config.eligibility_rules)
        except Exception as exc:  # defensive: filtering must never abort a message
            log.warning(
                "eligibility filter error for %s: %s",
                parsed.gmail_message_id,
                type(exc).__name__,
            )
            return EligibilityDecision(
                REVIEW_REQUIRED,
                "eligibility_filter_error",
                "uncertain",
                {"error": type(exc).__name__},
            )

    def _log_eligibility(self, message_id: str, decision: EligibilityDecision) -> None:
        self._log(
            message_id,
            "eligibility",
            decision.decision,
            metadata={
                "reason": decision.reason,
                "category": decision.category,
                "signals": decision.signals,
            },
        )

    def _process_non_eligible(
        self,
        message_id: str,
        parsed: ParsedEmail,
        decision: EligibilityDecision,
        *,
        dry_run: bool,
        record_id: str,
        archive_path: str,
        attempts: int,
        started: float,
    ) -> MessageResult:
        """Persist an archive-only or review-required decision without attention."""
        classification = eligibility_classification(
            decision, parsed, review_threshold=self.config.review_confidence
        )
        final_status = "needs_review" if decision.review_required else "persisted"
        if dry_run:
            return MessageResult(
                message_id,
                final_status,
                classification=classification,
                attention=0,
                dry_run=True,
                eligibility_decision=decision.decision,
                eligibility_reason=decision.reason,
            )
        try:
            payload = email_payload(
                parsed,
                classification,
                archive_path=archive_path,
                body_store_chars=self.config.body_store_chars,
                status=final_status,
                attempts=attempts,
                eligibility_decision=decision.decision,
                eligibility_reason=decision.reason,
            )
            payload["needs_review"] = decision.review_required
            self.pb.update_record(EMAILS, record_id, payload)
            self._log(
                message_id,
                "classify",
                "review_required" if decision.review_required else "archived_only",
                provider="eligibility",
                model="rules-v1",
                confidence=classification.confidence,
                metadata={
                    "category": classification.primary_category,
                    "eligibility_reason": decision.reason,
                },
            )
            self._log(
                message_id,
                "persist",
                final_status,
                provider="eligibility",
                model="rules-v1",
                confidence=classification.confidence,
                duration_ms=int((time.monotonic() - started) * 1000),
                metadata={
                    "category": classification.primary_category,
                    "importance": classification.importance,
                    "attention_items": 0,
                    "eligibility_reason": decision.reason,
                },
            )
            return MessageResult(
                message_id,
                final_status,
                classification=classification,
                record_id=record_id,
                attention=0,
                eligibility_decision=decision.decision,
                eligibility_reason=decision.reason,
            )
        except PocketBaseError as exc:
            self._record_failure(message_id, str(exc), attempts, {"id": record_id})
            raise ProcessingError(f"persistence failed: {exc}") from exc

    def _persist_attention(
        self,
        email_record_id: str,
        message_id: str,
        drafts: list[Any],
        classification: Classification,
    ) -> int:
        existing = self.pb.list_attention_for_email(email_record_id)
        by_key = {item.get("item_key"): item for item in existing}
        keep: set[str] = set()
        for draft in drafts:
            keep.add(draft.item_key)
            payload = {
                **draft.to_payload(),
                "email": email_record_id,
                "gmail_message_id": message_id,
            }
            match = by_key.get(draft.item_key)
            if match:
                # Never reset a human status (done/dismissed) on reprocessing.
                if match.get("status") not in {None, "", "open"}:
                    payload.pop("status", None)
                    payload.pop("source", None)
                self.pb.update_record(ATTENTION, match["id"], payload)
            else:
                self.pb.create_record(ATTENTION, payload)
        for item in existing:
            if (
                item.get("item_key") not in keep
                and item.get("source") in {"classifier", "heuristic", "auto"}
                and item.get("status") in {"open", None, ""}
            ):
                self.pb.delete_record(ATTENTION, item["id"])
        return len(drafts)

    def _record_failure(
        self, message_id: str, error: str, attempts: int, existing: dict[str, Any] | None
    ) -> None:
        terminal = attempts >= self.config.max_processing_attempts
        status = "failed" if terminal else "retry_pending"
        try:
            self._log(
                message_id,
                "process",
                status,
                error_type="processing_error",
                error_message=error,
                metadata={"attempts": attempts},
            )
            if existing and existing.get("id"):
                self.pb.update_record(
                    EMAILS,
                    existing["id"],
                    {
                        "processing_status": status,
                        "processing_attempts": attempts,
                        "last_error": redact(error, 1500),
                    },
                )
            elif not existing:
                # Nothing was persisted: leave a durable marker so the message
                # is retried even if the discovery cursor has moved past it.
                self._write_outbox(message_id, "", error)
        except PocketBaseError as exc:
            log.warning("could not record failure for %s: %s", message_id, exc)

    def _log(
        self,
        message_id: str,
        event_type: str,
        status: str,
        *,
        provider: str = "",
        model: str = "",
        confidence: float | None = None,
        error_type: str = "",
        error_message: str = "",
        duration_ms: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.pb.log_event(
            processing_log_payload(
                gmail_message_id=message_id,
                event_type=event_type,
                status=status,
                provider=provider,
                model=model,
                confidence=confidence,
                error_type=error_type,
                error_message=error_message,
                duration_ms=duration_ms,
                metadata=metadata,
            )
        )

    # ── outbox ──────────────────────────────────────────────────────────────

    def _write_outbox(self, message_id: str, archive_path: str, error: str) -> None:
        marker = self.config.outbox_dir / f"{message_id}.json"
        marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = marker.with_suffix(".tmp")
        payload = {
            "gmail_message_id": message_id,
            "archive_path": archive_path,
            "error": redact(error, 500),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            temp.replace(marker)
        except OSError as exc:
            log.error("could not write outbox marker for %s: %s", message_id, type(exc).__name__)

    def _outbox_ids(self) -> list[str]:
        if not self.config.outbox_dir.exists():
            return []
        return sorted(path.stem for path in self.config.outbox_dir.glob("*.json"))

    # ── sync ────────────────────────────────────────────────────────────────

    def sync(
        self,
        *,
        limit: int | None = None,
        dry_run: bool = False,
        force: bool = False,
        retry_failed: bool = False,
        query: str | None = None,
        reprocess: bool = False,
    ) -> SyncStats:
        if not dry_run:
            with sync_lock(self.config.state_dir / "sync.lock"):
                return self._sync(
                    limit=limit,
                    force=force,
                    retry_failed=retry_failed,
                    query=query,
                    dry_run=False,
                    reprocess=reprocess,
                )
        return self._sync(
            limit=limit,
            force=force,
            retry_failed=retry_failed,
            query=query,
            dry_run=True,
            reprocess=reprocess,
        )

    def _sync(
        self,
        *,
        limit: int | None,
        force: bool,
        retry_failed: bool,
        query: str | None,
        dry_run: bool,
        reprocess: bool,
    ) -> SyncStats:
        started = time.monotonic()
        stats = SyncStats()
        if not self.pb.health():
            raise PocketBaseError("PocketBase health check failed", kind="network")
        self.verify_collections()
        profile = self.gmail.profile()
        account = profile.get("emailAddress") or "unknown"
        if not account or account == "unknown":
            raise GmailError("Gmail profile did not report an email address")
        state = self.pb.get_sync_state(account) or {}
        query = (query if query is not None else self.config.gmail_query).strip()
        # Anchor history at the *start* of a backfill/rescan so messages that
        # arrive while it runs are caught by the next incremental pass.
        start_history_id = state.get("last_history_id") or str(profile.get("historyId") or "")

        # Recover interrupted persistence attempts first.
        outbox = self._outbox_ids()
        for message_id in outbox:
            try:
                result = self.process_message(
                    message_id,
                    dry_run=dry_run,
                    force=force,
                    retry_failed=retry_failed,
                )
                self._account(stats, result)
                if not dry_run and result.status in {"persisted", "needs_review", "duplicate"}:
                    (self.config.outbox_dir / f"{message_id}.json").unlink(missing_ok=True)
            except Exception as exc:
                stats.failed += 1
                log.error("outbox replay failed for %s: %s", message_id, redact(exc, 200))

        mode = "incremental"
        ids: list[str] = []
        truncated = False
        backfill_done = False
        page_token = state.get("backfill_page_token") or None
        backfill_offset = int(state.get("backfill_offset") or 0)
        anchor = state.get("backfill_before") or str(int(time.time()))

        if reprocess:
            mode = "reprocess"
            records = self.pb.list_records(
                EMAILS,
                per_page=limit or 200,
                sort="-received_at",
            ).get("items") or []
            ids = [record["gmail_message_id"] for record in records if record.get("gmail_message_id")]
            force = True
        elif not state.get("initial_sync_complete"):
            mode = "backfill"
            ids, page_token, backfill_offset, backfill_done, truncated = self._backfill_ids(
                query, anchor, page_token, backfill_offset, limit
            )
        elif state.get("last_history_id"):
            try:
                ids, head, expired = self.gmail.history_since(str(state["last_history_id"]))
            except GmailError as exc:
                log.warning("history sync failed (%s); scheduling a safe re-scan", redact(exc, 200))
                ids, page_token, backfill_offset, backfill_done, truncated = self._backfill_ids(
                    query, str(int(time.time())), None, 0, limit
                )
                mode = "rescan"
            else:
                if expired:
                    log.warning("Gmail history expired; scheduling a safe re-scan")
                    ids, page_token, backfill_offset, backfill_done, truncated = self._backfill_ids(
                        query, str(int(time.time())), None, 0, limit
                    )
                    mode = "rescan"
                else:
                    state["_new_history_id"] = head
                    if limit is not None and len(ids) > limit:
                        ids = ids[:limit]
                        truncated = True
        else:
            mode = "rescan"
            ids, page_token, backfill_offset, backfill_done, truncated = self._backfill_ids(
                query, str(int(time.time())), None, 0, limit
            )

        if limit is not None and len(ids) > limit:
            ids = ids[:limit]
            truncated = True
        stats.discovered = len(ids)
        log.info(
            "sync mode=%s account=%s discovered=%s limit=%s",
            mode,
            account,
            len(ids),
            limit,
        )

        newest: datetime | None = _parse_pb_date(state.get("last_successful_message_at"))
        run_id = f"{int(started)}-{account}"
        for message_id in ids:
            try:
                result = self.process_message(
                    message_id,
                    dry_run=dry_run,
                    force=force,
                    retry_failed=retry_failed,
                )
            except Exception as exc:
                stats.failed += 1
                log.error(
                    "message %s failed: %s: %s",
                    message_id,
                    type(exc).__name__,
                    redact(exc, 300),
                )
                continue
            self._account(stats, result)
            if result.classification and result.status != "needs_review":
                email = self.pb.get_email(message_id) or {}
                received = _parse_pb_date(email.get("received_at"))
                if received and (newest is None or received > newest):
                    newest = received
            if result.status == "needs_review":
                stats.needs_review += 1
            elif result.status == "duplicate":
                stats.duplicates += 1
            elif result.status in {"persisted", "classified"} and not result.skipped:
                stats.persisted += 1

        # Update the incremental cursor only when the batch completed cleanly.
        history_id = start_history_id
        if mode == "backfill" and backfill_done and stats.failed == 0:
            state["initial_sync_complete"] = True
        if mode == "incremental" and not truncated and stats.failed == 0:
            history_id = str(state.get("_new_history_id") or history_id)
        if mode == "rescan" and backfill_done and stats.failed == 0:
            history_id = start_history_id
            state["initial_sync_complete"] = True
        if mode == "backfill" and not backfill_done:
            state["initial_sync_complete"] = False
        if mode == "reprocess":
            history_id = start_history_id
        if state.get("initial_sync_complete") and mode != "incremental":
            page_token, backfill_offset = None, 0

        stats.duration_ms = int((time.monotonic() - started) * 1000)
        status = "idle" if stats.failed == 0 else "partial"
        if not dry_run:
            try:
                self.pb.upsert_sync_state(
                    account,
                    {
                        "last_sync_at": to_pb_date(datetime.now(timezone.utc)),
                        "last_history_id": history_id,
                        "last_successful_message_at": to_pb_date(newest) if newest else "",
                        "sync_status": status,
                        "last_error": "" if stats.failed == 0 else f"{stats.failed} message(s) failed",
                        "messages_processed": int(state.get("messages_processed") or 0) + stats.processed,
                        "messages_failed": int(state.get("messages_failed") or 0) + stats.failed,
                        "last_run_id": run_id,
                        "initial_sync_complete": bool(state.get("initial_sync_complete")),
                        "backfill_page_token": page_token or "",
                        "backfill_offset": backfill_offset,
                        "backfill_before": "" if state.get("initial_sync_complete") else anchor,
                    },
                )
            except PocketBaseError as exc:
                log.error("could not update sync state: %s", redact(exc, 300))
        log.info("sync finished: %s", stats.as_dict())
        return stats

    @staticmethod
    def _account(stats: SyncStats, result: MessageResult) -> None:
        if result.llm_failure:
            stats.llm_failures += 1
        if result.skipped:
            stats.skipped += 1
            return
        stats.processed += 1
        stats.attention_items += result.attention
        if result.eligibility_decision == ARCHIVE_ONLY:
            stats.archive_only += 1

    def _backfill_ids(
        self,
        query: str,
        anchor: str,
        page_token: str | None,
        page_offset: int,
        limit: int | None,
    ) -> tuple[list[str], str | None, int, bool, bool]:
        """Page through history older than ``anchor`` without skipping messages.

        A page is only marked consumed when every ID in it was fetched. If the
        run limit cuts a page short, ``page_offset`` records how far into that
        page this run got; the remainder is fetched next run.
        """
        collected: list[str] = []
        capacity = limit if limit is not None else 100_000
        full_query = f"{query} before:{anchor}".strip()
        done = False
        while len(collected) < capacity:
            page = self.gmail.list_ids_page(full_query, page_token=page_token, page_size=100)
            if not page.message_ids:
                done = True
                break
            window = page.message_ids[page_offset:]
            take = window[: capacity - len(collected)]
            collected.extend(take)
            page_offset += len(take)
            if page_offset >= len(page.message_ids):
                page_token = page.next_page_token
                page_offset = 0
                if not page_token:
                    done = True
                    break
            else:
                # Partial page: keep the token and offset for the next run.
                done = False
                break
        truncated = limit is not None and len(collected) >= capacity and not done
        return collected, page_token, page_offset, done, truncated


def _parse_pb_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def classification_from_record(record: dict[str, Any]) -> Classification:
    """Rebuild a classification from a PocketBase email record for review."""
    payload = {
        "primary_category": record.get("primary_category") or "uncertain",
        "tags": record.get("tags") or [],
        "importance": record.get("importance") or "low",
        "requires_attention": bool(record.get("requires_attention")),
        "requires_action": bool(record.get("requires_action")),
        "confidence": record.get("confidence") or 0.0,
        "summary": record.get("summary") or "",
        "reasoning": record.get("reasoning") or "",
        "action_items": record.get("action_items") or [],
        "deadlines": record.get("deadlines") or [],
        "financial_details": record.get("financial_details") or [],
        "people": record.get("people") or [],
        "organizations": record.get("organizations") or [],
        "reference_numbers": record.get("reference_numbers") or [],
        "suggested_follow_up": record.get("suggested_follow_up") or None,
    }
    from .models import parse_classification

    classification, _ = parse_classification(payload)
    classification.provider = record.get("classification_provider") or "unknown"
    classification.model = record.get("classification_model") or ""
    classification.version = record.get("classification_version") or ""
    classification.needs_review = bool(record.get("needs_review"))
    return classification
