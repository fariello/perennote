# Perennote

Perennote is a self-hosted personal relationship management (PRM) and correspondence studio. Perennote v1.0.0 combines a SQLAlchemy 2.0 and Alembic relational database (SQLite Write-Ahead Logging (WAL) in solo mode), lossless Excel (`.xlsx`) import and export, a compiled React and TypeScript browser studio served by FastAPI, an embedded single-loop async job runner for scheduled email delivery, encrypted credential storage, and automated off-site Git backup.

## Repository layout

Perennote separates public application code, private personal data, and external encryption keys so you can keep the software public while protecting contacts, correspondence archives, and credentials.

```mermaid
flowchart LR
    Build["Build time only: Node.js + Vite<br/>npm --prefix frontend ci && build"] -->|emits static dist| Code["perennote (public repo)<br/>FastAPI ASGI app, CLI, templates, static dist"]
    Code -->|reads PERENNOTE_DATA_DIR| Data["perennote-data (private repo)<br/>db, snapshots, sent, scheduled, media"]
    Key["~/.config/perennote/master.key (chmod 0600)<br/>External AEAD master key"] -->|runtime secret only| Code
    Data -->|git push via systemd backup timer| Remote["Private Git remote (off-site backup)"]
```

- **Public code repository (`perennote`):** Python package, FastAPI Asynchronous Server Gateway Interface (ASGI) app (`perennote/api.py`), React and TypeScript frontend source (`frontend/`), generic card templates, generic art assets, deployment scripts, and tests. This repository must not contain personal contacts, email addresses, phone numbers, or signature images.
- **Compiled frontend bundle (`perennote/static/dist/`):** Gitignored static Hypertext Markup Language (HTML), JavaScript, and Cascading Style Sheets (CSS) built from `frontend/` using Node.js and Vite at Continuous Integration (CI) or deploy time. Production servers require zero Node.js runtime once `perennote/static/dist/` is built.
- **Private data repository (`perennote-data`):** Your `profile.json`, handwritten signature image, imported workbooks, archived `.eml` files (`sent/` and `scheduled/`), local media derivatives (`media/`, excluded from Git backup by default), and deterministic SQL snapshots (`snapshots/db-dump.sql`). The live SQLite database (`db/perennote.db` and its WAL files) stays gitignored; backups commit `snapshots/db-dump.sql` instead.
- **External master encryption key (`~/.config/perennote/master.key`):** Stores the Authenticated Encryption with Associated Data (AEAD) master key outside both the code repository and the private backup repository with permissions `0600`. Because credentials in `workspace_credentials` are encrypted at rest with this external key, `snapshots/db-dump.sql` never contains plaintext Simple Mail Transfer Protocol (SMTP) passwords or tokens. Back up this key file separately; losing it makes stored encrypted credentials unrecoverable (contacts, history, and drafts remain readable in SQL dumps).

## Requirements

- **Runtime (solo production and local use):** Python 3.11 or newer with the pinned dependencies in `requirements.txt` (`fastapi`, `uvicorn[standard]`, `sqlalchemy`, `alembic`, `cryptography`, `openpyxl`, `httpx`, `python-multipart`). No Node.js runtime is required on production servers.
- **Build time (frontend compilation):** Node.js 22 (or 20+) and npm to compile `frontend/` into `perennote/static/dist/`.
- **Optional for production hosting:** Apache HTTP Server (`mod_proxy`, `mod_proxy_http`, `mod_headers`, `mod_env`, `mod_rewrite`) and user `systemd` services and timers.

## Quick start (solo mode)

1. Install Python dependencies and build the static frontend bundle:

   ```sh
   python3 -m pip install -r requirements.txt
   npm --prefix frontend ci
   npm --prefix frontend run build
   ```

2. Create a private data directory (or clone your private `perennote-data` repository) and restrict permissions:

   ```sh
   mkdir -p ~/perennote-data/assets ~/perennote-data/db
   chmod 700 ~/perennote-data
   cp profile.example.json ~/perennote-data/profile.json
   ```

3. Generate an external `0600` master encryption key outside both repositories:

   ```sh
   mkdir -p ~/.config/perennote
   chmod 700 ~/.config/perennote
   python3 -c "import os, base64; print(base64.urlsafe_b64encode(os.urandom(32)).decode())" > ~/.config/perennote/master.key
   chmod 600 ~/.config/perennote/master.key
   ```

4. Apply database migrations (or upgrade an existing prototype database with `migrate-proto`, described below):

   ```sh
   PERENNOTE_DATA_DIR=~/perennote-data alembic upgrade head
   ```

5. Start the solo FastAPI server locally with explicit loopback-only development authentication:

   ```sh
   PERENNOTE_MODE=solo \
   PERENNOTE_DEV_AUTH=1 \
   PERENNOTE_DATA_DIR=~/perennote-data \
   PERENNOTE_MASTER_KEY_FILE=~/.config/perennote/master.key \
   python3 -m uvicorn perennote.api:create_app_from_env --factory --host 127.0.0.1 --port 8855 --workers 1
   ```

   Open `http://127.0.0.1:8855/` in your browser. Always run solo mode with `--workers 1` so a single embedded async job runner owns SQLite writes and scheduled email delivery.

## Upgrading from a prototype database

If you have an existing local prototype SQLite database and `profile.json`, migrate them atomically in a single transaction into a fresh v1.0.0 database:

```sh
python3 -m perennote.cli migrate-proto \
  --source-db ~/perennote-data/db/perennote-proto.db \
  --source-profile ~/perennote-data/profile.json \
  --target-db ~/perennote-data/db/perennote.db
```

`migrate-proto` refuses to overwrite a non-empty target database unless you pass `--overwrite`. Keep a backup of your prototype database before retiring the prototype stack, because downgrading from v1.0.0 to the prototype schema is not supported.

## CLI commands

All commands accept `--data-dir <path>` or read the `PERENNOTE_DATA_DIR` environment variable.

| Command | Purpose |
| --- | --- |
| `migrate-proto --target-db <file>` | Atomically migrate a prototype SQLite database and `profile.json` into a v1.0.0 database. |
| `import-xlsx <file> [--overwrite]` | Import `Contacts` and `Directory` sheets into SQLite, preserving cell hyperlinks and comments. |
| `export-xlsx <file>` | Export current contacts, directory entries, and sent history to a styled `.xlsx` workbook. |
| `backup [--no-push]` | Dump SQLite to `snapshots/db-dump.sql` (pruning transient `background_jobs` and `generation_jobs` rows and excluding `media/` and `*.key` files by default), commit tracked changes in the private data repository, and push to the configured remote. |
| `restore [--overwrite]` | Rebuild `db/perennote.db` from `snapshots/db-dump.sql` after a server rebuild. |

## Production deployment (solo mode: uvicorn, Apache ProxyPass, and systemd)

Perennote v1.0.0 replaces Apache `mod_wsgi` and the legacy 1-minute `deploy/perennote-dispatcher.timer` with a single-worker `uvicorn` user `systemd` service (`deploy/perennote-web.service`) behind Apache `ProxyPass`.

1. Build the static frontend assets (`npm --prefix frontend ci && npm --prefix frontend run build`) on the build host or deployment checkout so `perennote/static/dist/` is present. No Node.js process runs at serving time.

2. Install and start `deploy/perennote-web.service` and `deploy/perennote-backup.timer` under `~/.config/systemd/user/`. Adjust `WorkingDirectory`, `PERENNOTE_DATA_DIR`, and `PERENNOTE_MASTER_KEY_FILE` in the unit files if your paths differ from `~/perennote`, `~/perennote-data`, and `~/.config/perennote/master.key`.

   ```sh
   mkdir -p ~/.config/systemd/user
   cp deploy/perennote-web.service deploy/perennote-backup.service deploy/perennote-backup.timer ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now perennote-web.service perennote-backup.timer
   ```

   `deploy/perennote-web.service` binds `uvicorn` to a Unix domain socket inside a restricted `RuntimeDirectory` (`0750`, no world permissions) with `--workers 1` and `PERENNOTE_MODE=solo`. Enable lingering (`loginctl enable-linger "$USER"`) so user services stay active when you are not logged in.

3. Retire the legacy dispatcher timer if you previously installed the prototype:

   ```sh
   systemctl --user disable --now perennote-dispatcher.timer perennote-dispatcher.service
   ```

   The embedded single-loop async job runner inside `perennote-web.service` handles scheduled email dispatch and startup recovery of stale `sending` jobs (`stale_review_required`) without cross-process SQLite contention.

4. Configure Apache `ProxyPass` on your authenticated virtual host (for example behind `auth_openidc`):

   ```sh
   sudo deploy/setup_apache_perennote.sh \
     --vhost /etc/apache2/sites-available/your-site.conf \
     --socket "/run/user/$(id -u)/perennote/perennote.sock" \
     --mount /internal/perennote
   ```

   The helper backs up the virtual host configuration, replaces any legacy `mod_wsgi` block idempotently, enables `ProxyPass` with `flushpackets=on` for Server-Sent Events (SSE), unsets untrusted `X-Forwarded-User` headers before forwarding non-empty `REMOTE_USER`, allows `PUT` and `PATCH`, raises `LimitRequestBody` to 25 MB, validates with `apache2ctl configtest`, and reloads Apache.

5. Daily off-site backup (`deploy/perennote-backup.timer`) runs `perennote backup`. It validates that every row in `workspace_credentials` is encrypted, prunes transient `background_jobs` and `generation_jobs` rows from the snapshot copy (while keeping their table definitions intact for restore), and excludes `media/` and all `*.key` files from Git staging by default.

## Disaster recovery

To restore your database on a new machine:

```sh
git clone <your-private-perennote-data-remote> ~/perennote-data
chmod 700 ~/perennote-data
python3 -m perennote.cli --data-dir ~/perennote-data restore
```

Restore your external `~/.config/perennote/master.key` (`chmod 600`) from your separate key backup, or re-enter your SMTP credentials if you generate a new master key.

## Invited hosted multi-tenant mode

Perennote v1.0.0 supports an optional invited multi-tenant deployment mode (`PERENNOTE_MODE=hosted`) designed for small, trusted groups of invited users. Hosted mode isolates tenant rows with PostgreSQL forced Row-Level Security (RLS), stores private per-workspace media and `.eml` archives in an S3-compatible object store, authenticates users through generic OpenID Connect (OIDC) or Google Sign-In with invite-only registration, runs background jobs in a standalone `perennote-worker` process, and enforces persistent per-workspace rate caps.

```mermaid
flowchart LR
    Browser["Browser (OIDC + Signed Cookie + CSRF)"] --> Web["FastAPI Web Tier (PERENNOTE_MODE=hosted)<br/>DB role: perennote_web (non-owner, NOBYPASSRLS)"]
    Web --> PG["PostgreSQL (FORCE ROW LEVEL SECURITY)<br/>22 tenant tables + rate limits"]
    Web --> S3["Private S3 / Cloudflare R2 / MinIO<br/>prefix/workspaces/{workspace_id}/..."]
    Worker["Standalone perennote-worker<br/>FOR UPDATE SKIP LOCKED"] --> PG
    Worker --> S3
    Worker --> Mail["Gmail OAuth (gmail.send) or<br/>IP-pinned TLS SMTP (ports 465/587/2525)"]
```

### Hosted mode security defaults

When `PERENNOTE_MODE=hosted` is active, Perennote fails closed on solo-only mechanisms:

- `ReverseProxyAuthAdapter` and `LocalDevAuthAdapter` are disabled; `X-Forwarded-User` headers are never trusted.
- Local Command-Line Interface (CLI) Large Language Model (LLM) drivers (`agy`, `opencode`, `kiro-cli`, `claude`, `codex`) and solo-only Markdown writing-style import/export return HTTP 403.
- The embedded solo web-process job loop is disabled inside FastAPI `lifespan`; run one or more standalone `perennote-worker` processes instead.
- Outbound HTTP LLM endpoints and workspace SMTP hosts are checked by `perennote/net_guard.py`, which blocks loopback, link-local, RFC 1918 private, Carrier-Grade NAT (CGNAT), cloud metadata, and IPv4-mapped IPv6 targets, enforces SMTP port allowlists (`465`, `587`, `2525` unless overridden via `PERENNOTE_ALLOWED_SMTP_PORTS`), pins connections to the validated IP address with full Transport Layer Security (TLS) hostname verification, and refuses plaintext SMTP downgrades.

### 1. Install hosted dependencies

Install the exact pinned hosted runtime dependencies (including `psycopg[binary]` and `boto3`), keeping solo `requirements.txt` free of hosted-only packages:

```sh
python3 -m pip install -r requirements-hosted.txt
npm --prefix frontend ci
npm --prefix frontend run build
```

### 2. Provision PostgreSQL roles and apply forced RLS migrations

Separate three PostgreSQL roles so the FastAPI web tier runs as a non-owner, non-superuser, `NOBYPASSRLS` role while migrations and cross-workspace job claiming stay isolated:

1. `perennote_migrator` (`NOSUPERUSER`, `BYPASSRLS`, owns the database, schema, and narrow `SECURITY DEFINER` pre-login membership lookup function): runs `alembic upgrade head`.
2. `perennote_worker` (`NOSUPERUSER`, `BYPASSRLS`): runs `perennote-worker` to claim rows across workspaces via `FOR UPDATE SKIP LOCKED`, then opens a `WorkspaceScopedSession` binding `app.workspace_id` for every job.
3. `perennote_web` (`NOSUPERUSER`, `NOBYPASSRLS`, non-owner of tables): runs the FastAPI web server. Every workspace request executes `SELECT set_config('app.workspace_id', :wid, true)` inside the transaction, and PostgreSQL `FORCE ROW LEVEL SECURITY` fails closed on all 22 tenant-scoped domain tables (plus hosted rate-limit tables) if `app.workspace_id` is unset or mismatched.

Generate the role-setup SQL template with `perennote/migrations/pg_roles.py`, replace the placeholder passwords, execute it as a cluster administrator, and then run Alembic as `perennote_migrator`:

```sh
python3 -c "from perennote.migrations.pg_roles import render_postgres_role_setup_sql; print(render_postgres_role_setup_sql('perennote'))"
PERENNOTE_DATABASE_URL="postgresql+psycopg://perennote_migrator:PASSWORD@db.example.internal:5432/perennote" \
  alembic upgrade head
```

### 3. Configure external master-key custody

Provide an external 256-bit Authenticated Encryption with Associated Data (AEAD) master key ring via `PERENNOTE_MASTER_KEY_FILE` (permissions `0600`, stored outside code and database backups) or secret-manager-injected `PERENNOTE_MASTER_KEYS` (`v1:<base64>,v2:<base64>` with `PERENNOTE_MASTER_KEY_VERSION=v2` for rotation). Never store master keys inside PostgreSQL or the S3 bucket.

### 4. Hosted environment variables

| Variable | Purpose |
| --- | --- |
| `PERENNOTE_MODE` | Set to `hosted` to enable hosted multi-tenant mode. |
| `PERENNOTE_DATABASE_URL` | PostgreSQL SQLAlchemy URL (`postgresql+psycopg://...`). Use `perennote_web` for web processes and `perennote_worker` for worker processes. |
| `PERENNOTE_MASTER_KEY_FILE` / `PERENNOTE_MASTER_KEYS` | External AEAD master key ring protecting `workspace_credentials`. |
| `PERENNOTE_SESSION_SECRET` | High-entropy HMAC signing secret (at least 32 random bytes) for HTTP-only `Secure` `SameSite=Lax` session and pre-login cookies. |
| `PERENNOTE_OIDC_ISSUER` | OIDC issuer URL (for example `https://accounts.google.com`). |
| `PERENNOTE_OIDC_CLIENT_ID`, `PERENNOTE_OIDC_CLIENT_SECRET` | OIDC client credentials. |
| `PERENNOTE_OIDC_REDIRECT_URI` | Exact operator-configured HTTPS callback URL (`https://app.example.com/api/auth/callback`). |
| `PERENNOTE_ALLOWED_EMAILS`, `PERENNOTE_ADMIN_EMAILS` | Comma-separated lowercase allowlists for invited registration and instance administrators (`/api/admin/invites`, `/api/admin/quotas`). |
| `PERENNOTE_S3_BUCKET`, `PERENNOTE_S3_PREFIX` | Private S3-compatible bucket and optional key prefix (`<prefix>/workspaces/<workspace_id>/<blob_key>`). |
| `PERENNOTE_S3_ENDPOINT_URL`, `PERENNOTE_S3_REGION` | Custom endpoint for Cloudflare R2 or MinIO and region name. |
| `PERENNOTE_S3_ACCESS_KEY_ID`, `PERENNOTE_S3_SECRET_ACCESS_KEY` | S3 credentials (or use IAM instance role / standard `AWS_*` env vars). |
| `PERENNOTE_S3_SSE`, `PERENNOTE_S3_KMS_KEY_ID` | Optional S3 server-side encryption (`AES256` or `aws:kms`) and KMS key ID. |
| `PERENNOTE_LINKEDIN_CLIENT_ID`, `PERENNOTE_LINKEDIN_CLIENT_SECRET`, `PERENNOTE_LINKEDIN_REDIRECT_URI` | Optional official LinkedIn OAuth 2.0 (`w_member_social`) integration. |
| `PERENNOTE_GMAIL_CLIENT_ID`, `PERENNOTE_GMAIL_CLIENT_SECRET`, `PERENNOTE_GMAIL_REDIRECT_URI` | Optional invited Gmail OAuth 2.0 (`gmail.send`) mail transport. |
| `PERENNOTE_ALLOWED_SMTP_PORTS` | Optional comma-separated SMTP port allowlist (defaults to `465,587,2525`). |
| `PERENNOTE_RATE_LIMIT_LLM_MAX`, `PERENNOTE_RATE_LIMIT_LLM_WINDOW_SECONDS` | Default per-workspace LLM generation quota (defaults to `60` requests per `3600` seconds; overridable per workspace via `PUT /api/admin/quotas/{workspace_id}`). |
| `PERENNOTE_RATE_LIMIT_MAIL_MAX`, `PERENNOTE_RATE_LIMIT_MAIL_WINDOW_SECONDS` | Default per-workspace outbound mail quota (defaults to `100` requests per `3600` seconds; overridable per workspace via `PUT /api/admin/quotas/{workspace_id}`). |

### 5. Run the hosted web tier and standalone worker

Run the web application behind HTTPS termination (multiple uvicorn workers are safe in hosted mode because PostgreSQL handles concurrency and jobs run out-of-process):

```sh
PERENNOTE_MODE=hosted \
python3 -m uvicorn perennote.api:create_app_from_env --factory --host 127.0.0.1 --port 8855 --workers 2
```

Run one or more standalone worker processes with the `perennote_worker` PostgreSQL role:

```sh
PERENNOTE_MODE=hosted \
PERENNOTE_DATABASE_URL="postgresql+psycopg://perennote_worker:PASSWORD@db.example.internal:5432/perennote" \
perennote-worker --poll-interval 0.5
```

Each worker performs startup recovery of stale `sending` jobs (`stale_review_required`, zero blind retries), claims jobs across `scheduled_jobs`, `generation_jobs`, and `background_jobs` using `FOR UPDATE SKIP LOCKED`, executes each job in a `WorkspaceScopedSession`, and drains cleanly on `SIGTERM` or `SIGINT`.

### Honest invited-scale limits (v1.0.0)

Perennote v1.0.0 hosted mode is built for invited personal and small-team deployments (friends, family, or a small organization) operated by a single administrator:

- Registration is strictly invite-only (operator email allowlist or single-use/bounded-use admin invite codes). Open public Software as a Service (SaaS) self-registration and subscription billing are out of scope for v1.0.0.
- Optional Gmail OAuth (`gmail.send`) is designed for Google OAuth testing mode with invited test users; formal Google Cloud Application Security Assessment (CASA) verification for public apps is out of scope for v1.0.0.
- Workspaces send mail through their own TLS-enforced SMTP provider or connected Gmail OAuth account; bulk transactional relays such as Amazon Simple Email Service (SES) or Postmark and additional social APIs (Bluesky, Mastodon, Facebook Pages) are deferred to v1.1+.

## Running tests

Build the frontend first so Playwright UI tests exercise the compiled bundle:

```sh
npm --prefix frontend ci
npm --prefix frontend exec tsc -- -p frontend/tsconfig.json --noEmit
npm --prefix frontend run build
python3 -m unittest discover -s tests -v
```

## License

Copyright (C) 2026 Gabriele Fariello. Perennote is licensed under the GNU Affero General Public License v3.0. See `LICENSE` for the full license text and `NOTICE` for copyright and attribution terms.
