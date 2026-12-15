# Configuration

Configuration comes from environment variables. `python-dotenv` loads an
optional `.env` from the project root **without overriding** existing variables.
The application never creates or rewrites `.env`. Copy `.env.example` and edit
it; keep it `0600`.

Secrets (`PB_PASSWORD`, `FREELLMAPI_API_KEY`, `PB_SERVICE_PASSWORD`) and OAuth
files are read from the environment/filesystem and never printed.

## Required

| Variable | Meaning |
| --- | --- |
| `PB_URL` | PocketBase base URL, with or without scheme. `/api` suffix is tolerated. |
| `PB_AUTH_EMAIL` | Superuser email (required for setup; optional at runtime with a service account). |
| `PB_PASSWORD` | Superuser password (same rule). |
| `LLM_VPS_URL` | OpenAI-compatible base URL. `/v1` is appended only if absent. |
| `FREELLMAPI_API_KEY` | Bearer token for the LLM endpoint. |

`LLM_VPS_URL` and `FREELLMAPI_API_KEY` are only required while
`ARCHIVIST_LLM_ENABLED=true`. With the LLM disabled, the service runs entirely
on heuristics.

## PocketBase service account (recommended for runtime)

| Variable | Meaning |
| --- | --- |
| `PB_SERVICE_EMAIL` | Email of the runtime account in `archivist_service`. |
| `PB_SERVICE_PASSWORD` | Its password. Must be set together with the email. |

Create it once with superuser credentials:

```bash
PB_SERVICE_EMAIL=archivist@example.org PB_SERVICE_PASSWORD='...' \
  python -m archivist pocketbase service-account
```

When both are present, runtime commands authenticate as that account; the
superuser password can then be removed from the service environment (keep it for
`pocketbase setup` maintenance). Collection rules require any authenticated
request.

## Gmail

| Variable | Default | Meaning |
| --- | --- | --- |
| `ARCHIVIST_GMAIL_CREDENTIALS` | `credentials/credentials.json` | OAuth desktop client secret. |
| `ARCHIVIST_GMAIL_TOKEN` | `token.json` | Authorized user token; refreshed atomically. |
| `ARCHIVIST_GMAIL_QUERY` | `in:inbox` | Discovery query for backfill/rescan. |
| `GMAIL_SCOPES` | `.../gmail.readonly` | Comma-separated scopes. Keep read-only. |

History synchronization only watches `INBOX` additions. Messages in spam/trash
or sent mail are outside the default attention scope.

## Archive and storage

| Variable | Default | Meaning |
| --- | --- | --- |
| `ARCHIVIST_DATA_DIR` | `data` | Lock, outbox, and state root. |
| `ARCHIVIST_ARCHIVE_DIR` | `data/archive` | Full-body archive. Must survive deploys. |
| `ARCHIVIST_ARCHIVE_RAW_EMAIL` | `false` | Store `original.eml` alongside parsed bodies. |
| `ARCHIVIST_ARCHIVE_ATTACHMENTS` | `false` | Download attachment bytes. Never executed. |
| `ARCHIVIST_BODY_STORE_CHARS` | `4000` | Body excerpt copied into PocketBase (0 = none). |

Set `ARCHIVIST_DATA_DIR=/var/lib/the-archivist` in production so upgrades that
replace the code directory cannot touch the archive.

## Eligibility filtering

The eligibility filter runs before LLM classification. It is deterministic and
works with the LLM disabled or unreachable.

| Variable | Default | Meaning |
| --- | --- | --- |
| `ARCHIVIST_ELIGIBILITY_CONFIG` | unset | Path to an optional JSON rules file (see `deploy/eligibility.example.json`). |
| `ARCHIVIST_INCLUDE_SENDERS` | unset | Comma-separated addresses forced to `attention_eligible`. |
| `ARCHIVIST_INCLUDE_DOMAINS` | unset | Comma-separated domains forced to `attention_eligible`. |
| `ARCHIVIST_EXCLUDE_SENDERS` | unset | Comma-separated addresses forced to `archive_only`. |
| `ARCHIVIST_EXCLUDE_DOMAINS` | unset | Comma-separated domains forced to `archive_only`. |
| `ARCHIVIST_EXCLUDED_CATEGORIES` | built-in noise list | Comma-separated notification categories archived without attention. |
| `ARCHIVIST_CONSEQUENTIAL_EXCEPTIONS` | built-in exception list | Comma-separated automated categories allowed through. |
| `ARCHIVIST_GITHUB_ALLOW` | issue, pull_request, review, review_request, comment, mention, discussion, invitation | GitHub event groups sent to classification. |
| `ARCHIVIST_GITHUB_DENY` | actions, dependabot, vanity, security_alert | GitHub event groups archived without attention. |

Environment list variables override the matching value from the JSON file or
the built-in default. JSON file format:

```json
{
  "include_senders": ["boss@example.org"],
  "include_domains": ["example.edu"],
  "exclude_senders": [],
  "exclude_domains": ["promotions.example.com"],
  "excluded_categories": ["marketing", "newsletter", "otp"],
  "consequential_exceptions": ["payment_failure", "domain_expiration"],
  "github_allow": ["issue", "pull_request", "review_request"],
  "github_deny": ["actions", "dependabot", "vanity", "security_alert"],
  "rules": [
    {
      "action": "include",
      "match": {"subject_contains": "security review"},
      "reason": "user_inclusion_rule"
    },
    {
      "action": "exclude",
      "match": {"domain": "noise.example"},
      "reason": "user_exclusion_rule"
    }
  ]
}
```

User rule matching is case-insensitive; all fields in `match` must match. Match
keys: `sender`, `sender_contains`, `domain`, `subject_contains`, `header_name`,
`header_contains`, `body_contains`. Explicit exclusions override generic
heuristics, except that a credible security incident (unauthorized access or an
account change) stays `attention_eligible`. Explicit inclusions override generic
exclusions. `rules` entries are evaluated in order and before the include/exclude
lists. Every decision is logged to `archivist_processing_log` as an `eligibility`
event with its reason and evidence signals, and stored on the email record as
`eligibility_decision` and `eligibility_reason`.

## Behaviour

| Variable | Default | Meaning |
| --- | --- | --- |
| `ARCHIVIST_LLM_MODEL` | `auto:fastest` | Must remain `auto:fastest`. |
| `ARCHIVIST_LLM_ENABLED` | `true` | `false` forces heuristic classification. |
| `ARCHIVIST_LLM_CONNECT_TIMEOUT` | `10` | TCP connect timeout, seconds. |
| `ARCHIVIST_LLM_REQUEST_TIMEOUT` | `90` | Read timeout, seconds. |
| `ARCHIVIST_LLM_MAX_ATTEMPTS` | `3` | Bounded retries with exponential backoff. |
| `ARCHIVIST_REVIEW_CONFIDENCE` | `0.55` | Below this, results enter review. |
| `ARCHIVIST_MAX_PROCESSING_ATTEMPTS` | `3` | Retry cap before `failed`. |
| `ARCHIVIST_LOG_LEVEL` | `INFO` | DEBUG/INFO/WARNING/ERROR. |

## URL normalization

`chat_completions_url` accepts:

- `https://host` → `https://host/v1/chat/completions`
- `https://host/v1` → `https://host/v1/chat/completions`
- `https://host/v1/chat/completions` → unchanged
- `https://host/api` → `https://host/api/v1/chat/completions`

It never double-appends `/v1` or `/chat/completions`.

## Validation

`Config.load()` reports all missing requirements at once. `doctor` distinguishes:

- **FAIL**: missing required configuration, unreachable PocketBase, missing
  collections, failed Gmail auth, failed LLM probe, unwritable directories.
- **WARN**: loose file permissions, LLM disabled, attachment archiving without
  raw archiving, unusual directory modes.

`config.redacted_summary()` is the only configuration object safe to print.
