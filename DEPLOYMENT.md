# Deployment (Ubuntu 24.04, ARM64)

The ingestion service is independent of Hermes. It runs as a one-shot systemd
service on a timer; the flock guard prevents overlapping runs. The reference
host is an Oracle Cloud Ubuntu VPS (ARM64). Do **not** copy a Fedora `.venv` to
the VPS; create a fresh one.

## 1. System packages and user

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip git rsync
sudo useradd --system --create-home --home-dir /var/lib/the-archivist \
     --shell /usr/sbin/nologin archivist
sudo install -d -m 0700 -o archivist -g archivist /var/lib/the-archivist
sudo install -d -m 0700 -o archivist -g archivist /opt/the-archivist
sudo install -d -m 0700 -o archivist -g archivist /etc/the-archivist
```

## 2. Deploy code

From the development machine (exclude secrets and local data):

```bash
rsync -av --delete \
  --exclude .venv --exclude data --exclude .env \
  --exclude token.json --exclude credentials \
  ./archivist ./tests ./deploy ./pyproject.toml ./README.md \
  ./ARCHITECTURE.md ./CONFIGURATION.md ./DEPLOYMENT.md ./SECURITY.md \
  user@vps:/tmp/the-archivist/
```

On the VPS:

```bash
sudo rsync -a --delete /tmp/the-archivist/ /opt/the-archivist/
sudo chown -R archivist:archivist /opt/the-archivist
sudo -u archivist python3 -m venv /opt/the-archivist/.venv
sudo -u archivist /opt/the-archivist/.venv/bin/pip install --upgrade pip
sudo -u archivist /opt/the-archivist/.venv/bin/pip install /opt/the-archivist
```

The package is installed into the venv; `python -m archivist` and the
`archivist` entry point both work. Keep `data/` out of the code directory (it is
also Git-ignored).

## 3. OAuth credentials, securely

1. In Google Cloud Console create an OAuth **Desktop app** client and download
   the JSON. Keep the project in testing mode and add the Gmail account as a
   test user.
2. Authenticate **on a trusted local machine** (recommended) or over an SSH
   tunnel:

   ```bash
   ssh -L 8765:localhost:8765 user@vps
   # on the VPS:
   sudo -u archivist \
     ARCHIVIST_GMAIL_CREDENTIALS=/etc/the-archivist/credentials.json \
     ARCHIVIST_GMAIL_TOKEN=/etc/the-archivist/token.json \
     /opt/the-archivist/.venv/bin/python -m archivist gmail auth --port 8765
   ```

   Open the printed URL locally and approve **read-only** Gmail access.
3. Transfer files with restrictive permissions:

   ```bash
   scp credentials.json user@vps:/tmp/credentials.json
   scp token.json user@vps:/tmp/token.json
   sudo install -m 0600 -o archivist -g archivist /tmp/credentials.json /etc/the-archivist/credentials.json
   sudo install -m 0600 -o archivist -g archivist /tmp/token.json /etc/the-archivist/token.json
   shred -u /tmp/credentials.json /tmp/token.json
   ```

Never place these inside a Git repository. The app refreshes tokens atomically
and rewrites `token.json` with mode `0600`; the service user must own the
directory.

## 4. Environment file

```bash
sudo install -m 0640 -o root -g archivist /opt/the-archivist/deploy/archivist.env.example \
     /etc/the-archivist/archivist.env
sudo editor /etc/the-archivist/archivist.env
```

Fill in PocketBase URL/credentials, LLM URL/key, and:

```ini
ARCHIVIST_DATA_DIR=/var/lib/the-archivist
ARCHIVIST_ARCHIVE_DIR=/var/lib/the-archivist/archive
ARCHIVIST_GMAIL_CREDENTIALS=/etc/the-archivist/credentials.json
ARCHIVIST_GMAIL_TOKEN=/etc/the-archivist/token.json
ARCHIVIST_LOG_LEVEL=INFO
```

No secrets in unit files or shell history. Environment files are read by
systemd, not expanded by a shell.

## 5. Provision PocketBase

Run once (superuser credentials required):

```bash
sudo systemd-run --uid=archivist --pipe --wait \
  --property=EnvironmentFile=/etc/the-archivist/archivist.env \
  /opt/the-archivist/.venv/bin/python -m archivist pocketbase setup
```

`systemd-run` passes the secrets through the service environment, not a shell
command line. Provisioning is idempotent. Verify:

```bash
sudo systemd-run --uid=archivist --pipe --wait \
  --property=EnvironmentFile=/etc/the-archivist/archivist.env \
  /opt/the-archivist/.venv/bin/python -m archivist pocketbase check --crud
```

Optional least-privilege runtime account:

```bash
sudo systemd-run --uid=archivist --pipe --wait \
  --property=EnvironmentFile=/etc/the-archivist/archivist.env \
  --setenv=PB_SERVICE_EMAIL=archivist@example.org \
  --setenv=PB_SERVICE_PASSWORD='strong-password' \
  /opt/the-archivist/.venv/bin/python -m archivist pocketbase service-account
```

Then add `PB_SERVICE_EMAIL`/`PB_SERVICE_PASSWORD` to the environment file and
restart the timer. The superuser password is still needed for future schema
maintenance; keep it in a root-only file used only during upgrades.

## 6. Initial synchronization

Start small and verify, then let the backfill cursor finish:

```bash
sudo systemd-run --uid=archivist --pipe --wait \
  --property=EnvironmentFile=/etc/the-archivist/archivist.env \
  /opt/the-archivist/.venv/bin/python -m archivist doctor
sudo systemd-run --uid=archivist --pipe --wait \
  --property=EnvironmentFile=/etc/the-archivist/archivist.env \
  /opt/the-archivist/.venv/bin/python -m archivist sync --limit 10 --dry-run
sudo systemd-run --uid=archivist --pipe --wait \
  --property=EnvironmentFile=/etc/the-archivist/archivist.env \
  /opt/the-archivist/.venv/bin/python -m archivist sync --limit 10
sudo systemd-run --uid=archivist --pipe --wait \
  --property=EnvironmentFile=/etc/the-archivist/archivist.env \
  /opt/the-archivist/.venv/bin/python -m archivist stats
```

Each run advances an intra-page backfill offset. Repeat `sync --limit 10` (or
run without a limit) until `initial_sync_complete` is true in `stats`. The
history cursor captured at the start of the backfill catches arrivals during
backfill on the next incremental run.

## 7. systemd service and timer

```bash
sudo install -m 0644 /opt/the-archivist/deploy/archivist.service /etc/systemd/system/
sudo install -m 0644 /opt/the-archivist/deploy/archivist.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now archivist.timer
```

The timer runs every 15 minutes with a small randomized delay. The service is
`Type=oneshot`; `flock` in `data/state/sync.lock` makes a second concurrent run
exit with code 3 instead of processing the same mailbox twice.

```bash
systemctl list-timers archivist.timer
journalctl -u archivist.service -n 100 --no-pager
sudo systemctl start archivist.service     # manual run
```

## 8. Health and monitoring

- `python -m archivist doctor` — exits 1 on fatal failures.
- `python -m archivist stats --json` — counts, review queue, sync state.
- PocketBase collections `archivist_processing_log` and `archivist_sync_state`
  are the operational audit trail.
- Alert on `archivist_sync_state.sync_status != "idle"`, a stale `last_sync_at`,
  or repeated `failed` processing states.

## 9. Updating without losing data

The archive and state live under `/var/lib/the-archivist`, outside the code
tree. To upgrade:

```bash
# build/test on the dev machine first
rsync ... user@vps:/tmp/the-archivist/
sudo systemctl stop archivist.timer
sudo rsync -a --delete /tmp/the-archivist/ /opt/the-archivist/
sudo chown -R archivist:archivist /opt/the-archivist
sudo -u archivist /opt/the-archivist/.venv/bin/pip install --upgrade /opt/the-archivist
sudo systemd-run --uid=archivist --pipe --wait \
  --property=EnvironmentFile=/etc/the-archivist/archivist.env \
  /opt/the-archivist/.venv/bin/python -m archivist pocketbase setup   # additive only
sudo systemd-run --uid=archivist --pipe --wait \
  --property=EnvironmentFile=/etc/the-archivist/archivist.env \
  /opt/the-archivist/.venv/bin/python -m archivist doctor
sudo systemctl start archivist.timer
```

Never delete `/etc/the-archivist`, `/var/lib/the-archivist`, PocketBase data, or
`token.json` during an upgrade. Schema provisioning only adds fields/indexes.

## 10. Backup and recovery

Back up independently:

1. **Archive**: `restic`/`rsync` `/var/lib/the-archivist/archive` plus `outbox`
   and `state`. These contain full email bodies and are highly sensitive;
   encrypt at rest.
2. **PocketBase**: use PocketBase's backup API/UI (or snapshot its `pb_data`).
   For a consistent pair, trigger a sync, then back up archive and PocketBase
   close together.
3. **Secrets**: keep `credentials.json`, `token.json`, and the env file in a
   password manager or encrypted offline storage — not in the same backup as
   plaintext email if that backup is shared.

Recovery order: restore PocketBase → restore archive → restore secrets/env →
run `python -m archivist pocketbase setup` (idempotent) → `doctor` → `sync`.
If PocketBase is restored to an older state, the unique `gmail_message_id`
index plus the archive and outbox prevent duplicate records; already-processed
messages are skipped.

## 11. Scheduling cadence

Every 15 minutes is a sensible default for a personal inbox. The service is
one-shot, so a slow run never overlaps the next: the next attempt exits with
the lock error and tries again on the following tick. Do not shorten below the
typical run duration. A cron entry is possible, but systemd gives journald
integration and `Persistent=true` catch-up after downtime.
