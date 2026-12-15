"""Operational CLI for The Archivist."""

from __future__ import annotations

import argparse
import json
import stat
import sys
import tempfile
from datetime import datetime, timezone
from typing import Any

from . import __version__
from .config import PROJECT_ROOT, Config
from .eligibility import ATTENTION_ELIGIBLE, evaluate_eligibility
from .errors import (
    ArchivistError,
    ConfigError,
    GmailError,
    LLMError,
    PocketBaseError,
    SyncLocked,
)
from .gmail import GmailClient
from .llm import LLMClient
from .logging_setup import configure_logging, redact
from .pipeline import ArchivistService, classification_from_record, plan_attention_items
from .pocketbase import (
    ATTENTION,
    EMAILS,
    LOG,
    SYNC_STATE,
    PocketBaseClient,
    collection_summary,
    to_pb_date,
)


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))


# ── doctor ───────────────────────────────────────────────────────────────────


def _check(checks: list[dict[str, str]], name: str, status: str, detail: str) -> None:
    checks.append({"name": name, "status": status, "detail": redact(detail, 500)})


def command_doctor(args: argparse.Namespace) -> int:
    checks: list[dict[str, str]] = []
    try:
        config = Config.load(strict=False)
    except ConfigError as exc:
        _check(checks, "configuration", "fail", str(exc))
        _emit_doctor(checks, args.json)
        return 2

    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 11):  # noqa: UP036 - defensive runtime diagnostic
        _check(checks, "python", "ok", f"Python {version} on {sys.platform}")
    else:
        _check(checks, "python", "fail", f"Python {version}; 3.11+ required")

    if config.problems:
        _check(checks, "configuration", "fail", "; ".join(config.problems))
    else:
        _check(checks, "configuration", "ok", "required environment variables are set")

    if not config.llm_enabled:
        _check(checks, "llm", "warn", "LLM disabled; heuristic fallback will be used")

    # Filesystem first: no network needed.
    for directory, label in ((config.archive_dir, "archive"), (config.data_dir, "data")):
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.NamedTemporaryFile(dir=directory, prefix=".doctor-", delete=True):
                pass
            mode = stat.S_IMODE(directory.stat().st_mode)
            if mode & 0o077:
                _check(checks, f"{label}_directory", "warn", f"{directory} is {oct(mode)}; prefer 0700")
            else:
                _check(checks, f"{label}_directory", "ok", f"{directory} writable")
        except OSError as exc:
            _check(checks, f"{label}_directory", "fail", f"{directory}: {type(exc).__name__}: {exc}")

    for path, label in (
        (config.gmail_credentials, "gmail_credentials"),
        (config.gmail_token, "gmail_token"),
    ):
        if not path.exists():
            _check(checks, label, "fail", f"missing: {path}")
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        status = "warn" if mode & 0o077 else "ok"
        _check(checks, label, status, f"{path} ({oct(mode)})")

    # PocketBase
    pb_error = ""
    pb: PocketBaseClient | None = None
    try:
        pb = PocketBaseClient(config, timeout=12)
        if pb.health():
            _check(checks, "pocketbase_health", "ok", f"reachable at {config.pocketbase_url}")
        else:
            _check(checks, "pocketbase_health", "fail", "health endpoint returned non-200")
            pb_error = "health"
        pb.login()
        role = "superuser" if pb.is_superuser else f"service account ({pb._auth_collection})"
        _check(checks, "pocketbase_auth", "ok", f"authenticated as {role}")
        summary = collection_summary(pb)
        missing = [name for name, info in summary.items() if not info.get("exists")]
        denied = [
            name
            for name, info in summary.items()
            if info.get("access") == "forbidden"
        ]
        if missing:
            _check(
                checks,
                "pocketbase_collections",
                "fail",
                "missing: " + ", ".join(missing) + "; run `python -m archivist pocketbase setup`",
            )
        elif denied:
            _check(
                checks,
                "pocketbase_collections",
                "fail",
                "runtime account denied: " + ", ".join(denied),
            )
        else:
            _check(checks, "pocketbase_collections", "ok", "all Archivist collections exist")
    except PocketBaseError as exc:
        pb_error = str(exc)
        _check(checks, "pocketbase", "fail", pb_error)

    # Gmail
    try:
        gmail = GmailClient(config)
        profile = gmail.profile()
        _check(
            checks,
            "gmail_auth",
            "ok",
            f"authenticated as {profile.get('emailAddress')} "
            f"({profile.get('messagesTotal', '?')} messages)",
        )
    except GmailError as exc:
        _check(checks, "gmail_auth", "fail", str(exc))

    # LLM
    if config.llm_enabled:
        try:
            check = LLMClient(config).check()
            if check.get("structured_output"):
                _check(checks, "llm_api", "ok", f"{check['endpoint']} model={check['model']}")
            else:
                _check(checks, "llm_api", "fail", check.get("error") or "structured output failed")
        except LLMError as exc:
            _check(checks, "llm_api", "fail", str(exc))
    else:
        _check(checks, "llm_api", "warn", "skipped (disabled)")

    # Consistency / hygiene
    if config.archive_attachments and not config.archive_raw_email:
        _check(
            checks,
            "archive_policy",
            "warn",
            "attachments are archived without raw .eml; set raw archiving too if desired",
        )
    else:
        _check(checks, "archive_policy", "ok", "raw/attachment archiving policy consistent")

    env_file = PROJECT_ROOT / ".env"
    if env_file.exists():
        mode = stat.S_IMODE(env_file.stat().st_mode)
        _check(
            checks,
            "env_file_permissions",
            "warn" if mode & 0o077 else "ok",
            f"{env_file} ({oct(mode)})",
        )

    if (config.gmail_token.exists() and config.gmail_token.stat().st_size > 0) and not pb_error:
        pass

    failures = sum(1 for c in checks if c["status"] == "fail")
    _emit_doctor(checks, args.json)
    return 1 if failures else 0


def _emit_doctor(checks: list[dict[str, str]], as_json: bool) -> None:
    if as_json:
        _print_json({"version": __version__, "checks": checks})
        return
    for item in checks:
        marker = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}[item["status"]]
        print(f"[{marker}] {item['name']}: {item['detail']}")
    failures = sum(1 for c in checks if c["status"] == "fail")
    warnings = sum(1 for c in checks if c["status"] == "warn")
    print(f"\n{len(checks)} checks: {failures} failed, {warnings} warning(s)")


# ── gmail ────────────────────────────────────────────────────────────────────


def command_gmail_profile(args: argparse.Namespace) -> int:
    config = Config.load()
    gmail = GmailClient(config)
    profile = gmail.profile()
    payload = {
        "email": profile.get("emailAddress"),
        "messages_total": profile.get("messagesTotal"),
        "threads_total": profile.get("threadsTotal"),
        "history_id": profile.get("historyId"),
    }
    _print_json(payload) if args.json else print(
        f"Account: {payload['email']}\n"
        f"Messages: {payload['messages_total']}  Threads: {payload['threads_total']}\n"
        f"History ID: {payload['history_id']}"
    )
    return 0


def command_gmail_test(args: argparse.Namespace) -> int:
    config = Config.load()
    gmail = GmailClient(config)
    profile = gmail.profile()
    print(f"Authenticated as {profile.get('emailAddress')}")
    if args.id:
        ids = [args.id]
    else:
        ids = list(gmail.list_message_ids(limit=args.limit))
    print(f"Fetched {len(ids)} message ID(s)")
    results = []
    for message_id in ids:
        parsed = gmail.fetch_message(message_id)
        results.append(
            {
                "id": parsed.gmail_message_id,
                "thread": parsed.gmail_thread_id,
                "subject": parsed.subject,
                "from": parsed.sender,
                "date": parsed.date.isoformat() if parsed.date else None,
                "text_chars": len(parsed.body_text),
                "html_chars": len(parsed.body_html),
                "attachments": len(parsed.attachments),
                "defects": parsed.defects,
            }
        )
    if args.json:
        _print_json(results)
    else:
        for item in results:
            print(
                f"- {item['id']} | {item['date'] or '?'} | {item['from']} | "
                f"{item['subject'][:80] or '(no subject)'} "
                f"[text {item['text_chars']}, html {item['html_chars']}, "
                f"attachments {item['attachments']}]"
            )
            for defect in item["defects"]:
                print(f"    defect: {defect}")
    return 0


def command_gmail_auth(args: argparse.Namespace) -> int:
    config = Config.load()
    gmail = GmailClient(config)
    print("Starting OAuth installed-app flow. A browser is not opened automatically.")
    print("If this is a remote VPS, forward the callback port first, e.g.:")
    print(f"  ssh -L {args.port}:localhost:{args.port} user@vps")
    path = gmail.authorize_interactive(port=args.port)
    print(f"Token saved to {path} with owner-only permissions.")
    return 0


# ── sync / classify ──────────────────────────────────────────────────────────


def command_sync(args: argparse.Namespace) -> int:
    config = Config.load()
    service = ArchivistService(config)
    stats = service.sync(
        limit=args.limit,
        dry_run=args.dry_run,
        force=args.force,
        retry_failed=args.retry_failed,
        query=args.query,
        reprocess=args.reprocess,
    )
    payload = stats.as_dict()
    if args.json:
        _print_json(payload)
    else:
        print("Synchronization " + ("preview (no writes)" if args.dry_run else "complete"))
        for key, value in payload.items():
            print(f"  {key.replace('_', ' ')}: {value}")
    return 0


def command_classify(args: argparse.Namespace) -> int:
    config = Config.load()
    if args.save:
        service = ArchivistService(config)
        result = service.process_message(args.message_id, force=args.force)
        payload = result.as_dict()
        _print_json(payload) if args.json else print(
            f"{payload['gmail_message_id']}: {payload['status']} "
            f"({payload.get('classification', {}).get('primary_category')}, "
            f"confidence {payload.get('classification', {}).get('confidence')})\n"
            f"Eligibility: {payload.get('eligibility_decision') or '-'} "
            f"({payload.get('eligibility_reason') or '-'})"
        )
        return 0
    service = ArchivistService(config)
    parsed = service.gmail.fetch_message(args.message_id)
    decision = evaluate_eligibility(parsed, config.eligibility_rules)
    if decision.decision != ATTENTION_ELIGIBLE:
        payload = {
            "gmail_message_id": parsed.gmail_message_id,
            "subject": parsed.subject,
            "sender": parsed.sender,
            "eligibility": decision.as_dict(),
        }
        if args.json:
            _print_json(payload)
        else:
            print(f"Message: {parsed.gmail_message_id}")
            print(f"Subject: {parsed.subject[:120]}")
            print(f"From: {parsed.sender}")
            print(f"Eligibility: {decision.decision} ({decision.reason})")
            print("Classification skipped: not attention eligible.")
        return 0
    classification, llm_error = service.classify(parsed)
    payload = classification.model_dump(mode="json")
    payload["gmail_message_id"] = parsed.gmail_message_id
    payload["subject"] = parsed.subject
    payload["sender"] = parsed.sender
    payload["eligibility"] = decision.as_dict()
    payload["llm_error"] = llm_error
    if args.json:
        _print_json(payload)
    else:
        print(f"Message: {parsed.gmail_message_id}")
        print(f"Subject: {parsed.subject[:120]}")
        print(f"From: {parsed.sender}")
        print(
            f"Category: {classification.primary_category}  "
            f"Importance: {classification.importance}  "
            f"Confidence: {classification.confidence}"
        )
        print(f"Needs review: {classification.needs_review}  Provider: {classification.provider}")
        print(f"Summary: {classification.summary}")
        if classification.action_items:
            print("Actions:")
            for item in classification.action_items:
                print(f"  - {item.description} (due {item.due_date or item.due_text or 'n/a'})")
        if classification.deadlines:
            print("Deadlines:")
            for deadline in classification.deadlines:
                print(f"  - {deadline.date_text or deadline.date_iso}: {deadline.description or ''}")
        if classification.financial_details:
            print("Financial:")
            for item in classification.financial_details:
                print(
                    f"  - {item.amount} {item.currency or '?'} "
                    f"(obligation={item.obligation}) {item.description or ''}"
                )
        if llm_error:
            print(f"LLM fallback: {llm_error}")
    return 0


# ── review ───────────────────────────────────────────────────────────────────


def _record_date(record: dict[str, Any]) -> str:
    return str(record.get("received_at") or record.get("created") or "")[:19]


def command_review_list(args: argparse.Namespace) -> int:
    config = Config.load()
    pb = PocketBaseClient(config)
    response = pb.list_records(
        EMAILS,
        filter="needs_review=true",
        sort="-received_at",
        per_page=args.limit,
    )
    items = response.get("items") or []
    if args.json:
        _print_json(
            [
                {
                    "record_id": item.get("id"),
                    "gmail_message_id": item.get("gmail_message_id"),
                    "received_at": item.get("received_at"),
                    "subject": item.get("subject"),
                    "sender": item.get("sender"),
                    "category": item.get("primary_category"),
                    "importance": item.get("importance"),
                    "confidence": item.get("confidence"),
                    "provider": item.get("classification_provider"),
                    "eligibility_decision": item.get("eligibility_decision"),
                    "eligibility_reason": item.get("eligibility_reason"),
                    "summary": item.get("summary"),
                }
                for item in items
            ]
        )
        return 0
    if not items:
        print("Review queue is empty.")
        return 0
    print(f"{len(items)} message(s) awaiting review (of {response.get('totalItems', len(items))}):")
    for item in items:
        print(
            f"- {item.get('id')} | {_record_date(item)} | "
            f"{item.get('primary_category')} / {item.get('importance')} "
            f"({item.get('confidence')}) | {str(item.get('subject') or '(no subject)')[:70]}"
        )
    return 0


def _get_email_record(pb: PocketBaseClient, record_id: str) -> dict[str, Any]:
    response = pb.list_records(EMAILS, filter=f"id={pb.quote(record_id)}", per_page=1)
    items = response.get("items") or []
    if not items:
        raise PocketBaseError(f"email record {record_id} not found")
    return items[0]


def command_review_show(args: argparse.Namespace) -> int:
    config = Config.load()
    pb = PocketBaseClient(config)
    record = _get_email_record(pb, args.record_id)
    payload = {
        "record_id": record.get("id"),
        "gmail_message_id": record.get("gmail_message_id"),
        "received_at": record.get("received_at"),
        "sender": record.get("sender"),
        "subject": record.get("subject"),
        "category": record.get("primary_category"),
        "importance": record.get("importance"),
        "confidence": record.get("confidence"),
        "provider": record.get("classification_provider"),
        "eligibility_decision": record.get("eligibility_decision"),
        "eligibility_reason": record.get("eligibility_reason"),
        "needs_review": record.get("needs_review"),
        "summary": record.get("summary"),
        "reasoning": record.get("reasoning"),
        "action_items": record.get("action_items"),
        "deadlines": record.get("deadlines"),
        "financial_details": record.get("financial_details"),
        "archive_path": record.get("archive_path"),
        "body_excerpt": str(record.get("body_text") or "")[:2000],
    }
    if args.json:
        _print_json(payload)
        return 0
    for key, value in payload.items():
        print(f"{key}: {value}")
    return 0


def command_review_decide(args: argparse.Namespace, *, approve: bool) -> int:
    config = Config.load()
    pb = PocketBaseClient(config)
    record = _get_email_record(pb, args.record_id)
    note = args.note or ("Approved after human review" if approve else "Rejected after human review")
    if approve:
        classification = classification_from_record(record)
        classification.needs_review = False
        drafts = plan_attention_items(
            classification,
            record.get("gmail_message_id") or "",
            source="human",
            include_review_pending=True,
        )
        service = ArchivistService(config, pocketbase=pb, gmail=GmailClient(config))
        created = service._persist_attention(record["id"], record.get("gmail_message_id") or "", drafts, classification)
        status = "persisted"
    else:
        items = pb.list_attention_for_email(record["id"])
        for item in items:
            if item.get("status") in {"open", None, ""}:
                pb.delete_record(ATTENTION, item["id"])
        created = 0
        status = "persisted"
    pb.update_record(
        EMAILS,
        record["id"],
        {
            "needs_review": False,
            "processing_status": status,
            "reviewed_at": to_pb_date(datetime.now(timezone.utc)),
            "review_notes": note[:1000],
        },
    )
    print(
        f"{'Approved' if approve else 'Rejected'} {record.get('gmail_message_id')} "
        f"({record.get('primary_category')}); attention items: {created}"
    )
    return 0


# ── stats / pocketbase / llm ─────────────────────────────────────────────────


def _count(pb: PocketBaseClient, collection: str, filter: str = "") -> int:
    return int(pb.list_records(collection, filter=filter, per_page=1).get("totalItems") or 0)


def command_stats(args: argparse.Namespace) -> int:
    config = Config.load()
    pb = PocketBaseClient(config)
    categories = [
        "action_required", "deadline", "financial", "account_security", "education",
        "employment", "legal", "travel", "personal_important", "informational",
        "newsletter", "marketing", "notification", "spam_like", "uncertain",
    ]
    payload: dict[str, Any] = {
        "emails": _count(pb, EMAILS),
        "needs_review": _count(pb, EMAILS, "needs_review=true"),
        "attention_open": _count(pb, ATTENTION, 'status="open"'),
        "processing_log_entries": _count(pb, LOG),
        "by_category": {
            category: _count(pb, EMAILS, f'primary_category="{category}"') for category in categories
        },
        "attention_by_kind": {
            kind: _count(pb, ATTENTION, f'status="open" && kind="{kind}"')
            for kind in ("action", "deadline", "financial", "security", "information")
        },
    }
    state = pb.first_record(SYNC_STATE, 'account_email!=""', sort="-last_sync_at")
    payload["sync_state"] = (
        {
            key: state.get(key)
            for key in (
                "account_email", "last_sync_at", "last_history_id", "sync_status",
                "last_error", "messages_processed", "messages_failed", "initial_sync_complete",
            )
        }
        if state
        else None
    )
    if args.json:
        _print_json(payload)
    else:
        print(f"Archived email records: {payload['emails']}")
        print(f"Awaiting review: {payload['needs_review']}")
        print(f"Open attention items: {payload['attention_open']}")
        print(f"Processing log entries: {payload['processing_log_entries']}")
        print("By category:")
        for category, count in payload["by_category"].items():
            if count:
                print(f"  {category}: {count}")
        print("Attention by kind:")
        for kind, count in payload["attention_by_kind"].items():
            if count:
                print(f"  {kind}: {count}")
        if payload["sync_state"]:
            print(f"Sync: {payload['sync_state']}")
    return 0


def command_pocketbase_check(args: argparse.Namespace) -> int:
    config = Config.load()
    pb = PocketBaseClient(config)
    reachable = pb.health()
    pb.login(force=True)
    summary = collection_summary(pb)
    result: dict[str, Any] = {
        "url": config.pocketbase_url,
        "reachable": reachable,
        "auth_collection": pb._auth_collection,
        "is_superuser": pb.is_superuser,
        "collections": summary,
    }
    if args.crud:
        marker = f"__archivist_selftest__{int(datetime.now().timestamp())}"
        record = pb.create_record(
            SYNC_STATE,
            {
                "account_email": marker,
                "sync_status": "selftest",
                "messages_processed": 0,
            },
        )
        try:
            fetched = pb.first_record(SYNC_STATE, f"account_email={pb.quote(marker)}")
            pb.update_record(SYNC_STATE, record["id"], {"messages_processed": 1})
            updated = pb.first_record(SYNC_STATE, f"account_email={pb.quote(marker)}")
            result["crud"] = {
                "created": bool(fetched),
                "updated": bool(updated and int(updated.get("messages_processed") or 0) == 1),
            }
        finally:
            pb.delete_record(SYNC_STATE, record["id"])
        result["crud"]["deleted"] = pb.first_record(
            SYNC_STATE, f"account_email={pb.quote(marker)}"
        ) is None
    _print_json(result) if args.json else _print_pocketbase_summary(result)
    missing = [name for name, info in summary.items() if not info.get("exists")]
    denied = [name for name, info in summary.items() if info.get("access") == "forbidden"]
    ok = result["reachable"] and not missing and not denied
    if args.crud:
        ok = ok and all(result["crud"].values())
    return 0 if ok else 1


def _print_pocketbase_summary(result: dict[str, Any]) -> None:
    print(f"PocketBase: {result['url']}")
    print(f"Reachable: {result['reachable']}")
    print(f"Authenticated via: {result['auth_collection']} (superuser={result['is_superuser']})")
    for name, info in result["collections"].items():
        if not info.get("exists"):
            print(f"- {name}: MISSING")
        elif info.get("fields") == "unknown (service account)":
            print(f"- {name}: present (record access: {info.get('access')})")
        else:
            print(f"- {name}: present, {info.get('fields')} fields, {info.get('indexes')} indexes")
    if "crud" in result:
        print(f"CRUD self-test: {result['crud']}")


def command_pocketbase_setup(args: argparse.Namespace) -> int:
    config = Config.load()
    pb = PocketBaseClient(config)
    report = pb.ensure_collections(dry_run=args.dry_run)
    _print_json(report) if args.json else (
        print("Collection provisioning " + ("preview" if args.dry_run else "complete")),
        print(json.dumps(report, indent=2)),
    )
    return 0


def command_pocketbase_service_account(args: argparse.Namespace) -> int:
    config = Config.load()
    pb = PocketBaseClient(config)
    result = pb.ensure_service_account()
    _print_json(result) if args.json else print(
        f"Service account {result['email']} {result['action']} in {result['collection']}.\n"
        "Set PB_SERVICE_EMAIL and PB_SERVICE_PASSWORD in the runtime environment."
    )
    return 0


def command_llm_check(args: argparse.Namespace) -> int:
    config = Config.load()
    result = LLMClient(config).check()
    _print_json(result) if args.json else (
        print(f"Endpoint: {result['endpoint']}"),
        print(f"Model: {result['model']}"),
        print(f"Reachable: {result['reachable']}"),
        print(f"Auth OK: {result['auth_ok']}"),
        print(f"Structured output: {result['structured_output']}"),
        print(f"Probe: {result.get('probe_category')} / {result.get('probe_confidence')}"),
        print(f"Error: {result.get('error')}") if result.get("error") else None,
    )
    return 0 if result.get("structured_output") else 1


# ── parser ───────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="archivist",
        description="The Archivist — private email intelligence and attention management.",
    )
    parser.add_argument("--version", action="version", version=f"archivist {__version__}")
    parser.add_argument("--log-level", default=None, help="override ARCHIVIST_LOG_LEVEL")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="diagnose configuration and integrations")
    doctor.add_argument("--json", action="store_true")
    doctor.set_defaults(func=command_doctor)

    gmail = sub.add_parser("gmail", help="Gmail inspection")
    gmail_sub = gmail.add_subparsers(dest="gmail_command", required=True)
    profile = gmail_sub.add_parser("profile", help="show the authenticated Gmail profile")
    profile.add_argument("--json", action="store_true")
    profile.set_defaults(func=command_gmail_profile)
    test = gmail_sub.add_parser("test", help="fetch and parse real inbox messages")
    test.add_argument("--id", help="specific Gmail message ID")
    test.add_argument("--limit", type=int, default=3)
    test.add_argument("--json", action="store_true")
    test.set_defaults(func=command_gmail_test)
    auth = gmail_sub.add_parser("auth", help="run the OAuth installed-app flow")
    auth.add_argument("--port", type=int, default=8765)
    auth.set_defaults(func=command_gmail_auth)

    sync = sub.add_parser("sync", help="synchronize the inbox")
    sync.add_argument("--limit", type=int, help="maximum messages this run")
    sync.add_argument("--dry-run", action="store_true", help="classify without writing")
    sync.add_argument("--force", action="store_true", help="reprocess already persisted messages")
    sync.add_argument("--retry-failed", action="store_true", help="retry messages past the attempt cap")
    sync.add_argument("--query", help="override the Gmail search query")
    sync.add_argument(
        "--reprocess",
        action="store_true",
        help="reclassify already persisted email records (after rule/model changes)",
    )
    sync.add_argument("--json", action="store_true")
    sync.set_defaults(func=command_sync)

    classify = sub.add_parser("classify", help="classify one message without persisting")
    classify.add_argument("message_id")
    classify.add_argument("--save", action="store_true", help="run the full pipeline and persist")
    classify.add_argument("--force", action="store_true")
    classify.add_argument("--json", action="store_true")
    classify.set_defaults(func=command_classify)

    review = sub.add_parser("review", help="human review queue")
    review_sub = review.add_subparsers(dest="review_command", required=True)
    review_list = review_sub.add_parser("list")
    review_list.add_argument("--limit", type=int, default=50)
    review_list.add_argument("--json", action="store_true")
    review_list.set_defaults(func=command_review_list)
    review_show = review_sub.add_parser("show")
    review_show.add_argument("record_id")
    review_show.add_argument("--json", action="store_true")
    review_show.set_defaults(func=command_review_show)
    review_approve = review_sub.add_parser("approve")
    review_approve.add_argument("record_id")
    review_approve.add_argument("--note")
    review_approve.set_defaults(func=lambda a: command_review_decide(a, approve=True))
    review_reject = review_sub.add_parser("reject")
    review_reject.add_argument("record_id")
    review_reject.add_argument("--note")
    review_reject.set_defaults(func=lambda a: command_review_decide(a, approve=False))

    stats = sub.add_parser("stats", help="aggregate counts")
    stats.add_argument("--json", action="store_true")
    stats.set_defaults(func=command_stats)

    pocketbase = sub.add_parser("pocketbase", help="PocketBase operations")
    pb_sub = pocketbase.add_subparsers(dest="pb_command", required=True)
    pb_check = pb_sub.add_parser("check", help="connectivity, auth, schema, optional CRUD test")
    pb_check.add_argument("--crud", action="store_true")
    pb_check.add_argument("--json", action="store_true")
    pb_check.set_defaults(func=command_pocketbase_check)
    pb_setup = pb_sub.add_parser("setup", help="idempotently provision collections")
    pb_setup.add_argument("--dry-run", action="store_true")
    pb_setup.add_argument("--json", action="store_true")
    pb_setup.set_defaults(func=command_pocketbase_setup)
    pb_service = pb_sub.add_parser("service-account", help="create/update the runtime auth account")
    pb_service.add_argument("--json", action="store_true")
    pb_service.set_defaults(func=command_pocketbase_service_account)

    llm = sub.add_parser("llm", help="LLM operations")
    llm_sub = llm.add_subparsers(dest="llm_command", required=True)
    llm_check = llm_sub.add_parser("check", help="reachability, auth, model and JSON probe")
    llm_check.add_argument("--json", action="store_true")
    llm_check.set_defaults(func=command_llm_check)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = Config.load(strict=False)
        level = args.log_level or config.log_level or "INFO"
    except Exception:
        level = args.log_level or "INFO"
    configure_logging(level)
    try:
        return int(args.func(args) or 0)
    except SyncLocked as exc:
        print(f"locked: {exc}", file=sys.stderr)
        return 3
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    except (GmailError, LLMError, PocketBaseError, ArchivistError) as exc:
        print(f"error: {redact(exc, 800)}", file=sys.stderr)
        return getattr(exc, "exit_code", 1) or 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
