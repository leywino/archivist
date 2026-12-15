# The Archivist

Private email intelligence and attention management. The Archivist is **not** an
email client: Gmail remains the source of truth and archive, while this service
decides which messages actually deserve attention, extracts structured facts,
and publishes them through PocketBase for Hermes and Almanac.

Most inbox traffic is noise. A deterministic eligibility filter runs before the
LLM: personal and professional correspondence, meaningful GitHub collaboration,
and consequential automated notices proceed to classification; newsletters,
marketing, receipts, OTPs, CI notifications, and routine alerts are archived
with no attention item and no LLM call. Ambiguous signal conflicts go to human
review, never straight to attention.

## What it does

- Incremental, read-only Gmail synchronization (OAuth, history cursor, safe backfill).
- Defensive MIME parsing, HTML-to-text normalization, attachment metadata.
- Deterministic eligibility filtering with explainable reasons and user rules.
- LLM classification into 15 categories with strict schema validation.
- Deterministic heuristic fallback when the LLM is down or returns invalid JSON.
- Deadline, action, financial, and security extraction without invented facts.
- Idempotent PocketBase persistence plus a local durable archive.
- Human review queue for uncertain classifications.
- Diagnostics, collection provisioning, and a concurrency-safe CLI.

## Requirements

- Python 3.11+ (tested on 3.14 locally; Ubuntu 24.04's 3.12 works).
- A Gmail OAuth desktop client (`credentials.json`) and authorized token.
- PocketBase (tested against 0.23+ schema format) with superuser credentials.
- An OpenAI-compatible endpoint exposing `auto:fastest`.

## Quick start (local)

```bash
cd /home/leywin/lab/the-archivist
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# Export PB_URL, PB_AUTH_EMAIL, PB_PASSWORD, LLM_VPS_URL, FREELLMAPI_API_KEY
# (or place them in .env; environment variables win).

.venv/bin/python -m archivist doctor
.venv/bin/python -m archivist pocketbase setup
.venv/bin/python -m archivist llm check
.venv/bin/python -m archivist gmail profile
.venv/bin/python -m archivist sync --limit 5 --dry-run
.venv/bin/python -m archivist sync --limit 5
.venv/bin/python -m archivist stats
```

Gmail authentication must already exist at `token.json` (read-only scope). If it
is missing, run `python -m archivist gmail auth --port 8765`; on a VPS forward
that port over SSH first. Never commit `credentials.json` or `token.json`.

## Commands

```text
python -m archivist doctor [--json]
python -m archivist gmail profile [--json]
python -m archivist gmail test [--id ID] [--limit N] [--json]
python -m archivist gmail auth [--port N]

python -m archivist sync [--limit N] [--dry-run] [--force]
                        [--retry-failed] [--reprocess] [--query Q] [--json]
python -m archivist classify <gmail_message_id> [--save] [--force] [--json]

python -m archivist review list [--limit N] [--json]
python -m archivist review show <record_id> [--json]
python -m archivist review approve <record_id> [--note TEXT]
python -m archivist review reject <record_id> [--note TEXT]

python -m archivist stats [--json]
python -m archivist pocketbase check [--crud] [--json]
python -m archivist pocketbase setup [--dry-run] [--json]
python -m archivist pocketbase service-account [--json]
python -m archivist llm check [--json]
```

Exit codes: `0` success, `1` operational failure, `2` configuration error,
`3` another sync holds the lock, `130` interrupted.

## Storage strategy

- **Gmail** keeps the original message.
- **Local archive** (`ARCHIVIST_ARCHIVE_DIR`, default `data/archive`) keeps the
  full plain-text and HTML body, all headers, attachment metadata, and per
  message metadata. Raw `.eml` (`original.eml`) and attachment downloads are
  opt-in and **disabled by default**.
- **PocketBase** keeps a bounded searchable body excerpt
  (`ARCHIVIST_BODY_STORE_CHARS`, default 4000), classification, extracted JSON,
  and the archive path. Full bodies are not duplicated in the database.
- Raw and HTML bodies never leave the machine unless sent to the configured LLM
  (text excerpt only, no attachments).

## PocketBase collections

| Collection | Purpose |
| --- | --- |
| `archivist_emails` | One record per Gmail message: metadata, eligibility decision/reason, classification, status, review flags. |
| `archivist_attention_items` | Only genuinely actionable/important items, linked to an email. |
| `archivist_processing_log` | Append-only audit of fetches, classifications, failures. |
| `archivist_sync_state` | Per-account cursor, backfill offset, cumulative counts. |

`python -m archivist pocketbase setup` is idempotent and never deletes data. It
adds missing fields/indexes, refuses incompatible schemas, and leaves unrelated
collections untouched. There is intentionally no separate review collection:
`needs_review` plus `reviewed_at`/`review_notes` on the email record is the
single source of truth.

## Tests

```bash
.venv/bin/pytest -q                                   # unit + E2E with fakes
ARCHIVIST_RUN_INTEGRATION=1 .venv/bin/pytest -q      # also touches real services
.venv/bin/ruff check archivist tests
```

Integration tests are skipped unless `ARCHIVIST_RUN_INTEGRATION=1`; they use
clearly marked test records and delete only those records.

## Documentation

- [ARCHITECTURE.md](ARCHITECTURE.md) — pipeline, states, idempotency, failure handling.
- [CONFIGURATION.md](CONFIGURATION.md) — every environment variable.
- [DEPLOYMENT.md](DEPLOYMENT.md) — Ubuntu 24.04 / ARM64 VPS and systemd.
- [SECURITY.md](SECURITY.md) — secrets, prompt injection, permissions, incident response.

## Non-negotiable behaviour

1. Gmail is the source of truth; messages are never deleted or modified.
2. Read-only Gmail scope by default. No sending, forwarding, or label changes.
3. Never lose an email because classification failed: archive first, then classify,
   persist last; failed messages are retried and outboxed.
4. Never duplicate a record: `gmail_message_id` is unique; content hashes catch
   cross-message duplicates.
5. Never invent deadlines, amounts, people, or obligations. Ambiguous dates are flagged.
6. Uncertain classifications go to review, not silently to attention.
7. LLM outage degrades to heuristics; it never stops the run.
8. Attachment content is never executed and downloading is opt-in.
