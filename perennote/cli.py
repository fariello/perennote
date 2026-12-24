#!/usr/bin/env python3
"""Command-line interface for Perennote (import, export, dispatch, backup, restore, dev server)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from . import backup as backup_mod
from . import config as cfg_mod
from . import db as db_mod
from . import jobs as jobs_mod
from . import mailer
from . import migrate_proto
from . import wsgi as wsgi_mod
from . import xlsx_io


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class QuietWSGIHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        sys.stderr.write(f"[perennote] {self.address_string()} - {format % args}\n")


def create_dev_server(
    host: str = "127.0.0.1",
    port: int = 8855,
    paths: cfg_mod.PerennotePaths | None = None,
) -> WSGIServer:
    state = wsgi_mod.PerennoteState(paths)
    app = wsgi_mod.create_wsgi_app(state)
    return make_server(
        host,
        port,
        app,
        server_class=ThreadingWSGIServer,
        handler_class=QuietWSGIHandler,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="perennote", description="Perennote CLI")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Private data directory (defaults to PERENNOTE_DATA_DIR or ./data).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_imp = sub.add_parser("import-xlsx", help="Import Contacts and Directory from an .xlsx workbook.")
    p_imp.add_argument("xlsx_path", type=Path)
    p_imp.add_argument("--overwrite", action="store_true", help="Overwrite existing contacts on ID match.")

    p_exp = sub.add_parser("export-xlsx", help="Export Contacts and Sent History to an .xlsx file.")
    p_exp.add_argument("out_path", type=Path)

    p_disp = sub.add_parser("dispatch", help="Send due scheduled emails.")
    p_disp.add_argument("--dry-run", action="store_true")

    p_bak = sub.add_parser("backup", help="Dump SQLite to snapshots/db-dump.sql, commit, and push data repo.")
    p_bak.add_argument("--no-push", action="store_true")
    p_bak.add_argument("--message", default=None)

    p_rest = sub.add_parser("restore", help="Rebuild SQLite database from snapshots/db-dump.sql.")
    p_rest.add_argument("--overwrite", action="store_true")

    p_srv = sub.add_parser("serve", help="Run a local development HTTP server.")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8855)

    p_wrk = sub.add_parser(
        "worker",
        help="Run the standalone hosted async job worker (PostgreSQL FOR UPDATE SKIP LOCKED).",
    )
    p_wrk.add_argument(
        "--database-url",
        default=None,
        help="SQLAlchemy database URL (defaults to PERENNOTE_DATABASE_URL).",
    )
    p_wrk.add_argument(
        "--poll-interval",
        type=float,
        default=0.5,
        help="Idle poll interval in seconds (default: 0.5).",
    )
    p_wrk.add_argument(
        "--once",
        action="store_true",
        help="Run startup stale-job recovery, drain currently due/queued jobs, and exit.",
    )

    p_mig = sub.add_parser(
        "migrate-proto",
        help="Atomically migrate a prototype SQLite database and profile.json into a v1.0.0 database.",
    )
    p_mig.add_argument(
        "--source-db",
        type=Path,
        default=None,
        help="Path to the prototype SQLite database (defaults to <data-dir>/db/perennote.db).",
    )
    p_mig.add_argument(
        "--source-profile",
        type=Path,
        default=None,
        help="Path to prototype profile.json (falls back to sibling profile.json or DEFAULT_PROFILE).",
    )
    target_group = p_mig.add_mutually_exclusive_group(required=True)
    target_group.add_argument(
        "--target-db",
        type=Path,
        default=None,
        help="Path to target v1.0.0 SQLite database file.",
    )
    target_group.add_argument(
        "--target-url",
        default=None,
        help="Target SQLAlchemy database URL (SQLite or PostgreSQL).",
    )
    p_mig.add_argument(
        "--workspace-name",
        default=None,
        help="Name for the migrated workspace (defaults to profile from_name or 'Personal').",
    )
    p_mig.add_argument(
        "--overwrite",
        action="store_true",
        help="Atomically clear existing target database rows before migrating.",
    )

    args = parser.parse_args(argv)

    if args.cmd == "worker":
        return _run_worker_cli(
            database_url=args.database_url,
            data_dir=args.data_dir,
            poll_interval=args.poll_interval,
            once=args.once,
        )

    if args.cmd == "migrate-proto":
        if args.source_db is not None:
            source_db = args.source_db
            source_profile = args.source_profile
        else:
            paths = cfg_mod.PerennotePaths.from_data_dir(args.data_dir)
            source_db = paths.db_path
            source_profile = args.source_profile if args.source_profile is not None else paths.profile_path
        try:
            stats = migrate_proto.migrate_prototype(
                source_db,
                source_profile=source_profile,
                target_db=args.target_db,
                target_url=args.target_url,
                workspace_name=args.workspace_name,
                overwrite=args.overwrite,
            )
        except (migrate_proto.MigrationError, FileNotFoundError, ValueError) as exc:
            sys.stderr.write(f"Migration failed: {exc}\n")
            return 2
        print(json.dumps(stats, indent=2))
        return 0

    paths = cfg_mod.PerennotePaths.from_data_dir(args.data_dir)
    paths.ensure_dirs()

    if args.cmd == "import-xlsx":
        stats = xlsx_io.import_workbook(args.xlsx_path, paths.db_path, overwrite_existing=args.overwrite)
        print(json.dumps(stats, indent=2))
        return 0

    if args.cmd == "export-xlsx":
        out = xlsx_io.export_workbook(paths.db_path, args.out_path)
        print(f"Exported workbook to {out}")
        return 0

    if args.cmd == "dispatch":
        results = mailer.dispatch_due_scheduled(paths, dry_run=args.dry_run)
        for item in results:
            err = f" ({item['error']})" if item.get("error") else ""
            print(f"[perennote-dispatcher] {item['id']} -> {item.get('to')}: {item['status']}{err}", flush=True)
        return 0

    if args.cmd == "backup":
        res = backup_mod.backup_data_repo(paths, push=not args.no_push, message=args.message)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "restore":
        sql_path = paths.snapshots_dir / "db-dump.sql"
        out = db_mod.restore_from_sql(sql_path, paths.db_path, overwrite=args.overwrite)
        print(f"Restored database to {out}")
        return 0

    if args.cmd == "serve":
        httpd = create_dev_server(args.host, args.port, paths)
        print(f"Perennote dev server listening on http://{args.host}:{args.port}/", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down.", flush=True)
        finally:
            httpd.server_close()
        return 0

    return 1


def _run_worker_cli(
    *,
    database_url: str | None = None,
    data_dir: Path | None = None,
    poll_interval: float = 0.5,
    once: bool = False,
) -> int:
    try:
        summary = asyncio.run(
            jobs_mod.run_standalone_worker(
                database_url=database_url,
                data_dir=data_dir,
                poll_interval_seconds=poll_interval,
                once=once,
            )
        )
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        sys.stderr.write(f"[perennote-worker] fatal error: {exc}\n")
        return 2
    if once:
        print(json.dumps(summary, indent=2))
    return 0


def worker_main(argv: list[str] | None = None) -> int:
    """Standalone console entrypoint for ``perennote-worker``."""
    parser = argparse.ArgumentParser(
        prog="perennote-worker",
        description="Perennote standalone hosted multi-tenant async job worker",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Private data directory (defaults to PERENNOTE_DATA_DIR or ./data).",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="SQLAlchemy database URL (defaults to PERENNOTE_DATABASE_URL).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=0.5,
        help="Idle poll interval in seconds (default: 0.5).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run startup stale-job recovery, drain currently due/queued jobs, and exit.",
    )
    args = parser.parse_args(argv)
    return _run_worker_cli(
        database_url=args.database_url,
        data_dir=args.data_dir,
        poll_interval=args.poll_interval,
        once=args.once,
    )


if __name__ == "__main__":
    raise SystemExit(main())
