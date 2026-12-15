# Architecture

## Component map

```
archivist/
  config.py         environment configuration, URL normalization, paths
  errors.py         typed exception hierarchy and exit codes
  logging_setup.py  structured-ish logging and secret redaction
  models.py         ParsedEmail, Classification, LLM schema validation, states
  gmail.py          OAuth, history/list pagination, raw fetch, MIME parsing
  archive.py        atomic local archive, path safety, attachment download
  eligibility.py    deterministic pre-classification filter, user rules, reason codes
  llm.py            OpenAI-compatible client, retries, JSON repair
  heuristics.py     deterministic fallback classifier and date/amount extraction
  attention.py      attention-item planning and deduplication
  pocketbase.py     REST client, idempotent schema provisioning, payload builders
  pipeline.py       per-message lifecycle, sync cursor, outbox, review helpers
  lock.py           flock-based single-flight guard
  cli.py            operational interface
```

Gmail, PocketBase, and the LLM are injected into `ArchivistService`, which is
what makes the pipeline testable without network access. There is no framework
layer beyond this; each module owns one external system or one transformation.

## Message lifecycle

```
discovered → fetched → eligibility → classified → persisted
                     ↘ archive_only (no LLM, no attention)
                     ↘ review_required (no LLM, needs_review)
                     ↘ failed / retry_pending
```

- **discovered** is implicit in the sync cursor; no record is created until the
  raw message has been retrieved and archived.
- **fetched** is written before eligibility and the LLM call, so an interrupted
  run has durable metadata and retry accounting.
- **eligibility** runs deterministically before classification. `archive_only`
  records are persisted with provider `eligibility`, importance `none`, and no
  attention items; `review_required` records are persisted as `needs_review` with
  no attention items. Neither path calls the LLM. `attention_eligible` continues
  to normal classification.
- **classified** is written after schema validation but before attention items.
- **persisted** is written last, only after attention items succeeded.
- **needs_review** is a successful terminal state for low-confidence results.
- **failed** means the retry cap was reached; **retry_pending** means it will be
  retried on the next run. `--retry-failed` or `--force` resets the cap.
- **duplicate** marks a different Gmail message whose body hash already exists.

A message is never marked persisted before its record and attention items are
written. Each stage failure is logged with a message ID, error type, and bounded
error text — never the body or credentials.

## Idempotency and recovery

- `gmail_message_id` has a unique PocketBase index. Re-processing updates the
  same record.
- `body_hash` (SHA-256 of normalized text) detects the same content delivered
  under different Gmail IDs. The duplicate gets a record with `duplicate_of` and
  no attention items.
- Attention item keys are deterministic hashes of message ID, kind, title, and
  due date. Reclassification updates items in place and removes stale automatic
  items, but never resets a human `done`/`dismissed` status.
- The archive writes to a temporary file and `os.replace`s it; permissions are
  `0600` files inside `0700` directories. Reusing a directory verifies the Gmail
  identity first and refuses to overwrite a foreign message.
- If PocketBase persistence fails after retrieval, the message is already in the
  archive and an outbox marker (`data/outbox/<id>.json`) is written. The next
  sync replays markers before discovery. Markers are only deleted after a
  terminal success state.
- If the archive write fails, the message is marked retryable; it is not
  persisted as if it succeeded.

## Incremental synchronization

The first run performs a **backfill** with a stable `before:<epoch>` anchor. It
pages through the inbox and stores a page token plus an intra-page offset, so a
`--limit` run can resume without skipping or repeating. Already-persisted
messages are skipped cheaply. When the backfill page set is exhausted and no
message failed, `initial_sync_complete` is set and the history ID captured at
the *start* of the backfill becomes the cursor.

Subsequent runs use Gmail `history.list` with `messageAdded` for the inbox. If
history is expired or the API returns 404, the service schedules a safe rescan
using the same anchored listing instead of losing messages. The cursor is only
advanced when a batch completed without failures and without truncation; if a
failure occurs, the next run re-lists the same window and skips successes.

The history ID is deliberately not advanced while a run is partial. This trades
a little repeat work for no loss. The flock guard prevents two runs from
interleaving.

## Eligibility filtering

`archivist/eligibility.py` is a separate, testable layer that runs after the
archive write and the fetched-stage persistence, and before any LLM call. It
returns one of three decisions with a stable reason code and evidence signals:

- **`attention_eligible`** - human correspondence, meaningful GitHub
  collaboration, or consequential automated notices (payment failure, domain or
  SSL expiration, service suspension, university/government/visa deadlines,
  insurance claims, signing requests, credible security incidents).
- **`archive_only`** - routine automated noise: marketing, newsletters, OTPs,
  routine Google/security alerts (including sign-in, app-access, and forwarding
  confirmations), GitHub Actions, Dependabot, repository vanity
  events, receipts, order/shipping updates, bank transactions/statements,
  subscription receipts, application acknowledgements, account activations,
  social notifications, product announcements. The email record and local
  archive are kept; no attention item is created and the LLM is not called.
- **`review_required`** - genuinely conflicting sender/content signals. The
  record is marked `needs_review`, no attention item is created, and the LLM is
  not called. The reason and signals stay inspectable through the processing log
  and the email record fields.

Evaluation order: explicit user rules (exclusions first, with a safety carve-out
for credible security incidents) -> GitHub event handling -> bulk/marketing
signals -> OTP -> security notifications -> consequential automation -> routine
notification categories -> human correspondence / ambiguous-signal review.
GitHub emails are interpreted by underlying event (issue, PR, review request,
review, comment, mention, discussion, invitation) rather than sender domain.
Human correspondence takes priority over sender address type: a personal message
from an automated-looking address can still be eligible, and an automated
template from a normal-looking address is archived.

Each decision is written to `archivist_processing_log` as an `eligibility`
event with `status` = decision and metadata `{reason, category, signals}`. The
email record also stores `eligibility_decision` and `eligibility_reason`. No full
body is duplicated in PocketBase. Archive-only reprocessing never deletes
existing attention items.

## Classification and extraction

The LLM prompt treats the email as untrusted content, delimits it, and forbids
following instructions inside it. The model receives headers, snippet, and a
bounded text excerpt (6000 chars) — never attachments.

Output is parsed into Pydantic models with tolerant normalization:

- unknown categories/tags are dropped or mapped to known categories;
- importance aliases and percentage confidences are normalized;
- invalid dates and absurd amounts become `null` with warnings;
- currency is never invented; a bare amount is flagged;
- missing facts stay missing.

One schema-repair call is allowed. If that also fails, or transport/auth fails,
the deterministic heuristic classifier runs. Heuristic confidence is capped
(0.25–0.8), and low-confidence results enter review. A failed LLM never loses
the message and never causes Gmail changes.

Noise categories (`newsletter`, `marketing`, `spam_like`) are forced to
importance `none`, no attention, and no extracted action/deadline/financial
items regardless of what the model claims.

## Attention planning

`archivist_emails` is the complete record. `archivist_attention_items` is a
selective projection:

- action items become `action`;
- explicit deadlines become `deadline` unless an action already covers the date;
- financial details become `financial` only when `obligation` is true;
- high/critical security notices become `security`;
- remaining high/critical attention becomes `information`.

Uncertain (`needs_review`) classifications create no items until a human
approves them. Newsletters/marketing never create items. Hermes and Almanac can
consume open items without any Gmail knowledge: kind, title, description,
importance, due date/text, amount/currency, confidence, and email relation.

## PocketBase schema strategy

- Text fields are used for category/importance/status so the vocabulary can
  evolve without migrations. `archivist_emails` adds the short text fields
  `eligibility_decision` and `eligibility_reason`; `pocketbase setup` adds
  missing fields idempotently and never recreates collections.
- Existing collections, indexes, records, Gmail message IDs, and idempotency
  behaviour are unchanged by the eligibility layer. JSON fields hold extracted arrays.
- Unique indexes: `gmail_message_id`, attention `item_key`, sync `account_email`.
- Query indexes: received date, status, review flag, category, body hash,
  attention status/due date.
- Processing log is append-only for runtime: create/list/view are allowed to
  authenticated users, update/delete are superuser-only.
- Collections require an authenticated request. Runtime can use a dedicated
  `archivist_service` auth account; superuser is only needed for setup and is
  optional at runtime.
- Provisioning inspects existing fields and indexes, adds only what is missing,
  and aborts on type conflicts. It never deletes collections or records.

See [README.md](README.md) for the storage split (full body on disk, bounded
excerpt in PocketBase).
