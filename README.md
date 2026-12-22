# Perennote

Perennote is a self-hosted personal relationship management (PRM) and correspondence studio. It combines a SQLite contact database, lossless Excel (`.xlsx`) import and export, a browser-based card composer with live preview, scheduled email delivery over Gmail SMTP, and automated off-site Git backup.

## Repository layout

Perennote separates public application code from private personal data so you can keep the software public while storing contacts, correspondence archives, and sender details in a private repository.

```mermaid
flowchart LR
    Code["perennote (public repo)<br/>WSGI app, CLI, templates, generic assets"] -->|reads PERENNOTE_DATA_DIR| Data["perennote-data (private repo)<br/>profile.json, signature, imports, snapshots, sent, scheduled"]
    Env["~/.config/perennote/smtp.env<br/>Gmail App Password (chmod 0600)"] -->|runtime secret only| Code
    Data -->|git push via systemd timer| Remote["Private Git remote (off-site backup)"]
```

- **Public code repository (`perennote`):** Python package, WSGI entrypoint, HTML/CSS/JS studio, generic card templates, generic art assets, deployment scripts, and unit tests. This repository must not contain personal contacts, emails, phone numbers, or signature images.
- **Private data repository (`perennote-data`):** Your `profile.json`, handwritten signature image, imported workbooks, archived `.eml` files (`sent/` and `scheduled/`), and deterministic SQL snapshots (`snapshots/db-dump.sql`). The live SQLite database (`db/perennote.db` and its WAL files) stays gitignored; backups commit `snapshots/db-dump.sql` instead.
- **Runtime secret file (`~/.config/perennote/smtp.env`):** Stores `GMAIL_APP_PASSWORD` outside both repositories with permissions `0600`.

## Requirements

- Python 3.11 or newer with `sqlite3` (standard library) and `openpyxl`.
- Optional for production hosting: Apache HTTP Server with `libapache2-mod-wsgi-py3` and user `systemd` timers.

## Quick start

1. Create a private data directory (or clone your private `perennote-data` repository) and restrict permissions:

   ```sh
   mkdir -p ~/perennote-data/assets
   chmod 700 ~/perennote-data
   cp profile.example.json ~/perennote-data/profile.json
   ```

2. Edit `~/perennote-data/profile.json` with your sender name, email address, default Bcc address, location, footer links, and optional signature PNG path (`assets/signature.png`).

3. Optional: configure a Gmail App Password for sending and scheduling:

   ```sh
   mkdir -p ~/.config/perennote
   chmod 700 ~/.config/perennote
   printf 'GMAIL_APP_PASSWORD=xxxx xxxx xxxx xxxx\n' > ~/.config/perennote/smtp.env
   chmod 600 ~/.config/perennote/smtp.env
   ```

4. Import an outreach workbook (preserving hyperlinks and cell comments):

   ```sh
   python3 -m perennote.cli --data-dir ~/perennote-data import-xlsx path/to/contacts.xlsx
   ```

5. Start the local development server:

   ```sh
   python3 -m perennote.cli --data-dir ~/perennote-data serve --host 127.0.0.1 --port 8855
   ```

   Open `http://127.0.0.1:8855/` in your browser.

## CLI commands

All commands accept `--data-dir <path>` or read the `PERENNOTE_DATA_DIR` environment variable.

| Command | Purpose |
| --- | --- |
| `import-xlsx <file> [--overwrite]` | Import `Contacts` and `Directory` sheets into SQLite, preserving cell hyperlinks and comments. |
| `export-xlsx <file>` | Export current `Contacts` and `Sent History` tables to a styled `.xlsx` workbook. |
| `dispatch [--dry-run]` | Deliver due scheduled messages from `scheduled_jobs`, refresh the `Date` header at send time, archive each `.eml`, and update the linked contact status. |
| `backup [--no-push]` | Dump SQLite to `snapshots/db-dump.sql`, commit tracked data changes in the private data repository, and push to the configured remote. |
| `restore [--overwrite]` | Rebuild `db/perennote.db` from `snapshots/db-dump.sql` after a server rebuild. |
| `serve [--host] [--port]` | Run the local WSGI development server. |

## Production deployment (Apache mod_wsgi and systemd)

### Apache mod_wsgi

Run the deployment helper against an existing authenticated Apache virtual host:

```sh
sudo deploy/setup_apache_perennote.sh \
  --vhost /etc/apache2/sites-available/your-site.conf \
  --data-dir /path/to/perennote-data \
  --mount /internal/perennote
```

The script backs up the virtual host configuration, mounts `wsgi.py` under a dedicated daemon process owned by the data directory owner, sets `PERENNOTE_DATA_DIR` on the location, runs `apache2ctl configtest`, and reloads Apache.

### User systemd timers

Install the dispatcher timer (every minute) and backup timer (daily) under `~/.config/systemd/user/`. Adjust `WorkingDirectory` and `PERENNOTE_DATA_DIR` in the two `.service` files if your repositories live outside `~/perennote` and `~/perennote-data`.

```sh
mkdir -p ~/.config/systemd/user
cp deploy/perennote-*.service deploy/perennote-*.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now perennote-dispatcher.timer perennote-backup.timer
```

Enable lingering (`loginctl enable-linger "$USER"`) if timers must run when you are not logged in.

## Disaster recovery

To restore your database on a new machine:

```sh
git clone <your-private-perennote-data-remote> ~/perennote-data
chmod 700 ~/perennote-data
python3 -m perennote.cli --data-dir ~/perennote-data restore
```

## Running tests

```sh
python3 -m unittest discover -s tests -v
```

## License

Copyright (C) 2026 Gabriele Fariello. Perennote is licensed under the GNU Affero General Public License v3.0. See `LICENSE` for the full license text and `NOTICE` for copyright and attribution terms.
