"""PocketBase persistence: client, schema provisioning, and payload builders.

Provisioning is idempotent: existing collections are inspected, missing fields
and indexes are added, and incompatible definitions abort with a clear error.
No collection or record is ever deleted by setup.

Runtime operations authenticate with a dedicated service account when
``PB_SERVICE_EMAIL``/``PB_SERVICE_PASSWORD`` are configured, and otherwise fall
back to the superuser (documented trade-off for a single-tenant deployment).
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
from datetime import date, datetime, timezone
from typing import Any

import requests
from pydantic import BaseModel

from .config import Config
from .errors import PocketBaseError, PocketBaseUnavailable, SchemaError
from .logging_setup import get_logger, redact
from .models import Classification, ParsedEmail

log = get_logger("pocketbase")

EMAILS = "archivist_emails"
LOG = "archivist_processing_log"
SYNC_STATE = "archivist_sync_state"
ATTENTION = "archivist_attention_items"
SERVICE_COLLECTION = "archivist_service"
AUTH_RULE = '@request.auth.id != ""'
PB_DATE_FMT = "%Y-%m-%d %H:%M:%S.%fZ"
MAX_ERROR_TEXT = 1500


# ── schema ───────────────────────────────────────────────────────────────────


def _text(name: str, required: bool = False, max_size: int = 0) -> dict[str, Any]:
    field: dict[str, Any] = {"name": name, "type": "text", "required": required}
    if max_size:
        field["max"] = max_size
    return field


def _json(name: str) -> dict[str, Any]:
    return {"name": name, "type": "json", "maxSize": 500000}


def _date(name: str) -> dict[str, Any]:
    return {"name": name, "type": "date"}


def _number(name: str) -> dict[str, Any]:
    return {"name": name, "type": "number"}


def _bool(name: str) -> dict[str, Any]:
    return {"name": name, "type": "bool"}


def _autodate(name: str, on_create: bool = True, on_update: bool = True) -> dict[str, Any]:
    return {"name": name, "type": "autodate", "onCreate": on_create, "onUpdate": on_update}


EMAIL_FIELDS: list[dict[str, Any]] = [
    _text("gmail_message_id", required=True),
    _text("gmail_thread_id"),
    _text("sender"),
    _text("sender_name"),
    _json("recipients"),
    _json("cc"),
    _json("bcc"),
    _text("subject"),
    _date("received_at"),
    _text("snippet"),
    _text("body_text"),
    _text("body_html"),
    _text("body_hash"),
    _text("archive_path"),
    _json("attachment_metadata"),
    _text("primary_category"),
    _json("tags"),
    _text("importance"),
    _bool("requires_attention"),
    _bool("requires_action"),
    _number("confidence"),
    _text("summary"),
    _text("reasoning"),
    _json("action_items"),
    _json("deadlines"),
    _json("financial_details"),
    _json("people"),
    _json("organizations"),
    _json("reference_numbers"),
    _text("suggested_follow_up"),
    _text("processing_status"),
    _text("classification_provider"),
    _text("classification_model"),
    _text("classification_version"),
    _json("validation_warnings"),
    _bool("needs_review"),
    _date("reviewed_at"),
    _text("review_notes"),
    _number("processing_attempts"),
    _text("last_error"),
    _text("duplicate_of"),
    _text("eligibility_decision"),
    _text("eligibility_reason"),
    _json("label_ids"),
    _autodate("created", on_update=False),
    _autodate("updated", on_create=False),
]

LOG_FIELDS: list[dict[str, Any]] = [
    _text("gmail_message_id"),
    _text("event_type"),
    _text("status"),
    _text("provider"),
    _text("model"),
    _number("confidence"),
    _text("error_type"),
    _text("error_message"),
    _number("duration_ms"),
    _json("metadata"),
    _autodate("created", on_update=False),
    _autodate("updated", on_create=False),
]

SYNC_FIELDS: list[dict[str, Any]] = [
    _text("account_email", required=True),
    _date("last_sync_at"),
    _text("last_history_id"),
    _date("last_successful_message_at"),
    _text("sync_status"),
    _text("last_error"),
    _number("messages_processed"),
    _number("messages_failed"),
    _text("last_run_id"),
    _bool("initial_sync_complete"),
    _text("backfill_page_token"),
    _number("backfill_offset"),
    _text("backfill_before"),
    _autodate("created", on_update=False),
    _autodate("updated", on_create=False),
]

ATTENTION_FIELDS: list[dict[str, Any]] = [
    {
        "name": "email",
        "type": "relation",
        "required": True,
        "collectionId": "",  # filled after emails collection exists
        "cascadeDelete": True,
        "minSelect": 1,
        "maxSelect": 1,
    },
    _text("gmail_message_id"),
    _text("item_key", required=True),
    _text("kind"),
    _text("title"),
    _text("description"),
    _text("importance"),
    _date("due_date"),
    _text("due_text"),
    _number("financial_amount"),
    _text("currency"),
    _text("status"),
    _text("source"),
    _number("confidence"),
    _json("metadata"),
    _autodate("created", on_update=False),
    _autodate("updated", on_create=False),
]

COLLECTION_SPECS: list[dict[str, Any]] = [
    {
        "name": EMAILS,
        "fields": EMAIL_FIELDS,
        "indexes": [
            "CREATE UNIQUE INDEX `idx_archivist_emails_gmail_id` ON `archivist_emails` (`gmail_message_id`)",
            "CREATE INDEX `idx_archivist_emails_received_at` ON `archivist_emails` (`received_at`)",
            "CREATE INDEX `idx_archivist_emails_status` ON `archivist_emails` (`processing_status`)",
            "CREATE INDEX `idx_archivist_emails_review` ON `archivist_emails` (`needs_review`)",
            "CREATE INDEX `idx_archivist_emails_category` ON `archivist_emails` (`primary_category`)",
            "CREATE INDEX `idx_archivist_emails_body_hash` ON `archivist_emails` (`body_hash`)",
        ],
        "rules": {k: AUTH_RULE for k in ("listRule", "viewRule", "createRule", "updateRule", "deleteRule")},
    },
    {
        "name": LOG,
        "fields": LOG_FIELDS,
        "indexes": [
            "CREATE INDEX `idx_archivist_log_message` ON `archivist_processing_log` (`gmail_message_id`)",
            "CREATE INDEX `idx_archivist_log_created` ON `archivist_processing_log` (`created`)",
        ],
        # Append-only audit trail: runtime may create/list, never update/delete.
        "rules": {"listRule": AUTH_RULE, "viewRule": AUTH_RULE, "createRule": AUTH_RULE, "updateRule": None, "deleteRule": None},
    },
    {
        "name": SYNC_STATE,
        "fields": SYNC_FIELDS,
        "indexes": [
            "CREATE UNIQUE INDEX `idx_archivist_sync_account` ON `archivist_sync_state` (`account_email`)",
        ],
        "rules": {k: AUTH_RULE for k in ("listRule", "viewRule", "createRule", "updateRule", "deleteRule")},
    },
    {
        "name": ATTENTION,
        "fields": ATTENTION_FIELDS,
        "indexes": [
            "CREATE UNIQUE INDEX `idx_archivist_attention_key` ON `archivist_attention_items` (`item_key`)",
            "CREATE INDEX `idx_archivist_attention_email` ON `archivist_attention_items` (`email`)",
            "CREATE INDEX `idx_archivist_attention_status` ON `archivist_attention_items` (`status`)",
            "CREATE INDEX `idx_archivist_attention_due` ON `archivist_attention_items` (`due_date`)",
        ],
        "rules": {k: AUTH_RULE for k in ("listRule", "viewRule", "createRule", "updateRule", "deleteRule")},
    },
]


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    return url.rstrip("/")


def to_pb_date(value: datetime | date | None) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        moment = value
    else:
        moment = datetime(value.year, value.month, value.day)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%d %H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def from_pb_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


# ── payloads ─────────────────────────────────────────────────────────────────


def _json_ready(model: Any) -> Any:
    if isinstance(model, BaseModel):
        return json.loads(model.model_dump_json())
    if isinstance(model, list):
        return [_json_ready(item) for item in model]
    return model


def email_payload(
    parsed: ParsedEmail,
    classification: Classification | None = None,
    *,
    archive_path: str = "",
    body_store_chars: int = 4000,
    status: str = "fetched",
    attempts: int = 1,
    last_error: str = "",
    duplicate_of: str = "",
    eligibility_decision: str = "",
    eligibility_reason: str = "",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "gmail_message_id": parsed.gmail_message_id,
        "gmail_thread_id": parsed.gmail_thread_id,
        "sender": parsed.sender,
        "sender_name": parsed.sender_name,
        "recipients": parsed.recipients,
        "cc": parsed.cc,
        "bcc": parsed.bcc,
        "subject": parsed.subject,
        "received_at": to_pb_date(parsed.date),
        "snippet": parsed.snippet[:1000],
        "body_text": parsed.body_text[:body_store_chars] if body_store_chars else "",
        "body_html": "",  # full HTML stays in the local archive
        "body_hash": parsed.body_hash,
        "archive_path": archive_path,
        "attachment_metadata": [a.to_dict() for a in parsed.attachments],
        "processing_status": status,
        "processing_attempts": attempts,
        "last_error": redact(last_error, MAX_ERROR_TEXT) if last_error else "",
        "duplicate_of": duplicate_of,
        "eligibility_decision": eligibility_decision,
        "eligibility_reason": eligibility_reason,
        "label_ids": parsed.label_ids,
    }
    if classification is not None:
        payload.update(
            {
                "primary_category": classification.primary_category,
                "tags": classification.tags,
                "importance": classification.importance,
                "requires_attention": classification.requires_attention,
                "requires_action": classification.requires_action,
                "confidence": classification.confidence,
                "summary": classification.summary,
                "reasoning": classification.reasoning,
                "action_items": _json_ready(classification.action_items),
                "deadlines": _json_ready(classification.deadlines),
                "financial_details": _json_ready(classification.financial_details),
                "people": classification.people,
                "organizations": classification.organizations,
                "reference_numbers": classification.reference_numbers,
                "suggested_follow_up": classification.suggested_follow_up or "",
                "classification_provider": classification.provider,
                "classification_model": classification.model,
                "classification_version": classification.version,
                "validation_warnings": classification.validation_warnings,
                "needs_review": classification.needs_review,
            }
        )
    return payload


def attention_item_key(gmail_message_id: str, kind: str, ordinal: int = 0) -> str:
    """Stable identity for an attention slot, independent of model wording."""
    material = f"{gmail_message_id}|{kind}|{ordinal}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def processing_log_payload(
    *,
    gmail_message_id: str,
    event_type: str,
    status: str,
    provider: str = "",
    model: str = "",
    confidence: float | None = None,
    error_type: str = "",
    error_message: str = "",
    duration_ms: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "gmail_message_id": gmail_message_id,
        "event_type": event_type,
        "status": status,
        "provider": provider,
        "model": model,
        "confidence": confidence,
        "error_type": error_type[:100],
        "error_message": redact(error_message, MAX_ERROR_TEXT) if error_message else "",
        "duration_ms": duration_ms,
        "metadata": metadata or {},
    }


# ── client ───────────────────────────────────────────────────────────────────


class PocketBaseClient:
    def __init__(self, config: Config, session: requests.Session | None = None, timeout: float = 20):
        self.config = config
        self.url = normalize_url(config.pocketbase_url)
        self.session = session or requests.Session()
        self.timeout = timeout
        self._token: str | None = None
        self._auth_collection: str | None = None
        self.is_superuser = False

    # transport -------------------------------------------------------------

    def _send(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
        auth: bool = True,
    ) -> requests.Response:
        headers = {"Accept": "application/json"}
        if auth and self._token:
            headers["Authorization"] = self._token
        try:
            return self.session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=timeout or self.timeout,
            )
        except requests.Timeout as exc:
            raise PocketBaseUnavailable("PocketBase request timed out") from exc
        except requests.RequestException as exc:
            raise PocketBaseUnavailable(
                f"PocketBase is unreachable: {type(exc).__name__}: {redact(exc, 200)}"
            ) from exc

    @staticmethod
    def _error(response: requests.Response) -> str:
        try:
            payload = response.json()
            if isinstance(payload, dict) and payload.get("message"):
                return redact(payload["message"], 500)
        except ValueError:
            pass
        return redact(response.text or "no error body", 300)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
        auth: bool = True,
        retry: bool = True,
    ) -> requests.Response:
        url = f"{self.url}/api/{path.lstrip('/')}"
        response = self._send(method, url, params=params, json_body=json_body, timeout=timeout, auth=auth)
        if response.status_code == 401 and retry:
            self._token = None
            self.login(force=True)
            response = self._send(method, url, params=params, json_body=json_body, timeout=timeout, auth=auth)
        if response.status_code == 429 or 500 <= response.status_code < 600:
            time.sleep(0.5)
            response = self._send(method, url, params=params, json_body=json_body, timeout=timeout, auth=auth)
        if response.status_code >= 400:
            raise PocketBaseError(
                f"{method} {path} failed ({response.status_code}): {self._error(response)}",
                status=response.status_code,
            )
        return response

    # auth ------------------------------------------------------------------

    def login(self, *, force: bool = False, superuser: bool | None = None) -> str:
        if self._token and not force:
            return self._token
        if not self.url:
            raise PocketBaseError("PB_URL is not configured", kind="config")
        use_superuser = superuser
        if use_superuser is None:
            use_superuser = not (
                self.config.pocketbase_service_email and self.config.pocketbase_service_password
            )
        if use_superuser:
            email = self.config.pocketbase_email
            password = self.config.pocketbase_password
            collection = "_superusers"
        else:
            email = self.config.pocketbase_service_email
            password = self.config.pocketbase_service_password
            collection = SERVICE_COLLECTION
            if not email or not password:
                raise PocketBaseError("service credentials are incomplete", kind="config")
        try:
            response = self._send(
                "POST",
                f"{self.url}/api/collections/{collection}/auth-with-password",
                json_body={"identity": email, "password": password},
                auth=False,
            )
        except PocketBaseUnavailable:
            raise
        if response.status_code != 200:
            raise PocketBaseError(
                f"authentication failed for {email} via {collection}: {self._error(response)}",
                kind="auth",
                status=response.status_code,
            )
        token = (response.json() or {}).get("token")
        if not token:
            raise PocketBaseError("authentication returned no token", kind="auth")
        self._token = token
        self._auth_collection = collection
        self.is_superuser = collection == "_superusers"
        if not self.is_superuser:
            log.info("PocketBase runtime authenticated as service account %s", email)
        return token

    def health(self) -> bool:
        response = self._send("GET", f"{self.url}/api/health", auth=False, timeout=8)
        return response.status_code == 200

    # collections -----------------------------------------------------------

    def get_collection(self, name: str) -> dict[str, Any] | None:
        self.login()
        response = self._send("GET", f"{self.url}/api/collections/{urllib.parse.quote(name)}")
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise PocketBaseError(
                f"could not inspect collection {name}: {self._error(response)}",
                status=response.status_code,
            )
        return response.json()

    def list_collections(self) -> list[dict[str, Any]]:
        self.login()
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            response = self.request(
                "GET", "collections", params={"page": page, "perPage": 200, "skipTotal": 1}
            )
            payload = response.json()
            items.extend(payload.get("items", []))
            if page >= payload.get("totalPages", 1):
                break
            page += 1
        return items

    @staticmethod
    def collection_fields(collection: dict[str, Any]) -> list[dict[str, Any]]:
        return list(collection.get("fields") or collection.get("schema") or [])

    def create_collection(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.login()
        try:
            return self.request("POST", "collections", json_body=payload).json()
        except PocketBaseError as exc:
            # PocketBase <0.23 calls the field list "schema".
            if "fields" in str(exc).lower() and "fields" in payload:
                legacy = {k: v for k, v in payload.items() if k != "fields"}
                legacy["schema"] = payload["fields"]
                return self.request("POST", "collections", json_body=legacy).json()
            raise

    def update_collection(self, collection_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.login()
        return self.request(
            "PATCH", f"collections/{urllib.parse.quote(collection_id)}", json_body=payload
        ).json()

    def ensure_collections(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Create missing collections and safely add missing fields/indexes."""
        self.login(superuser=True)
        report: dict[str, Any] = {"created": [], "updated": [], "unchanged": [], "warnings": []}
        emails = self.get_collection(EMAILS)
        for spec in COLLECTION_SPECS:
            name = spec["name"]
            desired_fields = [dict(field) for field in spec["fields"]]
            if name == ATTENTION:
                if emails is None and dry_run:
                    report["warnings"].append("attention items deferred until archivist_emails exists")
                    continue
                emails = emails or self.get_collection(EMAILS)
                if not emails:
                    raise SchemaError("archivist_emails must exist before attention items")
                for field in desired_fields:
                    if field["name"] == "email":
                        field["collectionId"] = emails["id"]
            existing = self.get_collection(name)
            if existing is None:
                if dry_run:
                    report["created"].append(name)
                    continue
                payload = {
                    "name": name,
                    "type": "base",
                    "fields": desired_fields,
                    "indexes": spec["indexes"],
                    **spec["rules"],
                }
                self.create_collection(payload)
                report["created"].append(name)
                log.info("created PocketBase collection %s", name)
                continue

            current = self.collection_fields(existing)
            current_names = {field.get("name") for field in current}
            missing = [field for field in desired_fields if field.get("name") not in current_names]
            conflicts: list[str] = []
            for field in desired_fields:
                match = next((f for f in current if f.get("name") == field.get("name")), None)
                if match and match.get("type") != field.get("type"):
                    conflicts.append(
                        f"{name}.{field['name']} is {match.get('type')}, expected {field.get('type')}"
                    )
            if conflicts:
                raise SchemaError("incompatible existing schema: " + "; ".join(conflicts))

            existing_indexes = list(existing.get("indexes") or [])
            missing_indexes = [idx for idx in spec["indexes"] if idx not in existing_indexes]
            rule_updates = {
                key: value
                for key, value in spec["rules"].items()
                if existing.get(key) != value
            }
            if missing or missing_indexes or rule_updates:
                if dry_run:
                    report["updated"].append(
                        {
                            "collection": name,
                            "added_fields": [f["name"] for f in missing],
                            "added_indexes": len(missing_indexes),
                        }
                    )
                    continue
                payload = {
                    "fields": [*current, *missing],
                    "indexes": [*existing_indexes, *missing_indexes],
                    **rule_updates,
                }
                self.update_collection(existing["id"], payload)
                report["updated"].append(
                    {
                        "collection": name,
                        "added_fields": [f["name"] for f in missing],
                        "added_indexes": len(missing_indexes),
                    }
                )
                log.info(
                    "updated PocketBase collection %s (+%s fields, +%s indexes)",
                    name,
                    len(missing),
                    len(missing_indexes),
                )
            else:
                report["unchanged"].append(name)
        return report

    def ensure_service_account(self) -> dict[str, Any]:
        """Create the dedicated runtime auth collection and account."""
        self.login(superuser=True)
        email = self.config.pocketbase_service_email
        password = self.config.pocketbase_service_password
        if not email or not password:
            raise PocketBaseError(
                "set PB_SERVICE_EMAIL and PB_SERVICE_PASSWORD to provision a service account",
                kind="config",
            )
        if not self.config.pocketbase_email or not self.config.pocketbase_password:
            raise PocketBaseError(
                "superuser credentials (PB_AUTH_EMAIL/PB_PASSWORD) are required to provision accounts",
                kind="config",
            )
        collection = self.get_collection(SERVICE_COLLECTION)
        if collection is None:
            payload = {
                "name": SERVICE_COLLECTION,
                "type": "auth",
                "fields": [
                    _text("name"),
                    _autodate("created", on_update=False),
                    _autodate("updated", on_create=False),
                ],
                "indexes": [
                    f"CREATE UNIQUE INDEX `idx_{SERVICE_COLLECTION}_email` ON `{SERVICE_COLLECTION}` (`email`)"
                ],
                "passwordAuth": {"enabled": True, "identityFields": ["email"]},
            }
            collection = self.create_collection(payload)
            log.info("created PocketBase auth collection %s", SERVICE_COLLECTION)
        response = self.request(
            "GET",
            f"collections/{SERVICE_COLLECTION}/records",
            params={"filter": f'email="{email}"', "perPage": 1},
        ).json()
        items = response.get("items", [])
        body = {"email": email, "password": password, "passwordConfirm": password, "verified": True}
        if items:
            self.request(
                "PATCH",
                f"collections/{SERVICE_COLLECTION}/records/{items[0]['id']}",
                json_body=body,
            )
            action = "updated"
        else:
            self.request("POST", f"collections/{SERVICE_COLLECTION}/records", json_body=body)
            action = "created"
        return {"collection": SERVICE_COLLECTION, "email": email, "action": action}

    def collection_record_access(self, name: str) -> str:
        """Probe record access without requiring superuser schema rights.

        Returns ``ok``, ``missing`` or ``forbidden``.
        """
        response = self._send(
            "GET",
            f"{self.url}/api/collections/{urllib.parse.quote(name)}/records",
            params={"page": 1, "perPage": 1, "skipTotal": 1},
        )
        if response.status_code == 200:
            return "ok"
        if response.status_code == 404:
            return "missing"
        return "forbidden"

    # records ---------------------------------------------------------------

    def create_record(self, collection: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.login()
        return self.request("POST", f"collections/{collection}/records", json_body=payload).json()

    def update_record(
        self, collection: str, record_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        self.login()
        return self.request(
            "PATCH", f"collections/{collection}/records/{record_id}", json_body=payload
        ).json()

    def delete_record(self, collection: str, record_id: str) -> None:
        self.login()
        self.request("DELETE", f"collections/{collection}/records/{record_id}")

    def list_records(
        self,
        collection: str,
        *,
        filter: str = "",
        sort: str = "-created",
        per_page: int = 50,
        page: int = 1,
        fields: str = "",
    ) -> dict[str, Any]:
        self.login()
        params: dict[str, Any] = {"page": page, "perPage": per_page, "sort": sort}
        if filter:
            params["filter"] = filter
        if fields:
            params["fields"] = fields
        return self.request("GET", f"collections/{collection}/records", params=params).json()

    def first_record(self, collection: str, filter: str, sort: str = "-created") -> dict[str, Any] | None:
        response = self.list_records(collection, filter=filter, sort=sort, per_page=1)
        items = response.get("items") or []
        return items[0] if items else None

    @staticmethod
    def quote(value: str) -> str:
        """Escape a value for a PocketBase filter string."""
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def get_email(self, gmail_message_id: str) -> dict[str, Any] | None:
        return self.first_record(EMAILS, f"gmail_message_id={self.quote(gmail_message_id)}")

    def find_email_by_body_hash(self, body_hash: str, exclude_id: str = "") -> dict[str, Any] | None:
        filter = f"body_hash={self.quote(body_hash)}"
        if exclude_id:
            filter += f" && gmail_message_id!={self.quote(exclude_id)}"
        return self.first_record(EMAILS, filter)

    def upsert_email(self, payload: dict[str, Any], existing_id: str | None = None) -> dict[str, Any]:
        if existing_id:
            return self.update_record(EMAILS, existing_id, payload)
        return self.create_record(EMAILS, payload)

    def find_attention_item(self, item_key: str) -> dict[str, Any] | None:
        return self.first_record(ATTENTION, f"item_key={self.quote(item_key)}")

    def list_attention_for_email(self, email_id: str) -> list[dict[str, Any]]:
        response = self.list_records(
            ATTENTION,
            filter=f"email={self.quote(email_id)}",
            per_page=200,
            sort="created",
        )
        return response.get("items") or []

    def get_sync_state(self, account_email: str) -> dict[str, Any] | None:
        return self.first_record(SYNC_STATE, f"account_email={self.quote(account_email)}")

    def upsert_sync_state(self, account_email: str, payload: dict[str, Any]) -> dict[str, Any]:
        existing = self.get_sync_state(account_email)
        if existing:
            return self.update_record(SYNC_STATE, existing["id"], payload)
        payload = {**payload, "account_email": account_email}
        return self.create_record(SYNC_STATE, payload)

    def log_event(self, payload: dict[str, Any]) -> None:
        """Audit failures must not break the pipeline; they are logged locally."""
        try:
            self.create_record(LOG, payload)
        except PocketBaseError as exc:
            log.warning("could not write processing log entry: %s", exc)


def collection_summary(client: PocketBaseClient) -> dict[str, Any]:
    names = [spec["name"] for spec in COLLECTION_SPECS]
    summary: dict[str, Any] = {}
    for name in names:
        if client.is_superuser:
            collection = client.get_collection(name)
            if collection is None:
                summary[name] = {"exists": False}
                continue
            fields = client.collection_fields(collection)
            summary[name] = {
                "exists": True,
                "id": collection.get("id"),
                "fields": len(fields),
                "indexes": len(collection.get("indexes") or []),
                "listRule": collection.get("listRule"),
            }
            continue
        access = client.collection_record_access(name)
        summary[name] = {
            "exists": access != "missing",
            "access": access,
            "fields": "unknown (service account)",
        }
    return summary
