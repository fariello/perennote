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
