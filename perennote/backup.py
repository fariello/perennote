"""Off-site Git backup and deterministic SQL snapshot export for solo Perennote data repositories.

Copies the live SQLite database through SQLite's online backup API into an
ephemeral ``0600`` snapshot copy, verifies every ``workspace_credentials`` row
is a valid AEAD ciphertext envelope (failing closed on plaintext credentials),
prunes transient ``background_jobs`` and ``generation_jobs`` rows in the copy
only while preserving full DDL for restore, and excludes ``media/`` (unless
opted in via ``include_media=True``) and all ``*.key`` master-key files from
Git staging.
"""

from __future__ import annotations

import fcntl
import os
import secrets
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config as cfg_mod
from . import crypto as crypto_mod
from . import db as db_mod

TRANSIENT_JOB_TABLES: tuple[str, ...] = ("background_jobs", "generation_jobs")


class BackupSecurityError(RuntimeError):
    """Raised when backup preflight detects unencrypted credentials or forbidden key files."""


def _git(data_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(data_dir), *args],
        text=True,
        capture_output=True,
        check=check,
    )


def _create_ephemeral_0600_file(directory: Path, *, prefix: str, suffix: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{prefix}{secrets.token_hex(8)}{suffix}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    return path


def _inspect_table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {str(row[0]) for row in rows if row and row[0]}


def _verify_encrypted_credentials(conn: sqlite3.Connection) -> None:
    """Fail closed if any ``workspace_credentials`` row is not a valid AEAD ciphertext envelope."""
    rows = conn.execute(
        "SELECT id, workspace_id, key_version, ciphertext FROM workspace_credentials ORDER BY rowid ASC"
    ).fetchall()
    for cred_id, workspace_id, key_version, ciphertext in rows:
        if (
            not isinstance(key_version, str)
            or not key_version.strip()
            or not isinstance(ciphertext, str)
            or not crypto_mod.is_valid_envelope(ciphertext, expected_key_version=key_version)
        ):
            raise BackupSecurityError(
                "Backup refused: unencrypted or invalid credential envelope detected in "
                f"workspace_credentials (id={cred_id!r}, workspace_id={workspace_id!r})."
            )


def _write_atomic_0600_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(target))
        if os.name == "posix":
            os.chmod(target, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def dump_pruned_sql(db_path: Path, sql_out_path: Path) -> Path:
    """Create a deterministic SQL snapshot via SQLite's online backup API without mutating ``db_path``.

    Supports both Perennote v1.0.0 and prototype SQLite databases. Validates all
    ``workspace_credentials`` envelopes (failing closed on plaintext) and strips
    rows from ``background_jobs`` and ``generation_jobs`` in the ephemeral copy
    while keeping their ``CREATE TABLE`` DDL intact for SQL restore.
    """
    resolved_db = Path(db_path).expanduser().resolve()
    if not resolved_db.is_file():
        db_mod.init_db(resolved_db)

    sql_out_path.parent.mkdir(parents=True, exist_ok=True)
    ephemeral_db = _create_ephemeral_0600_file(
        sql_out_path.parent,
        prefix=".snapshot-copy-",
        suffix=".db",
    )

    try:
        src_uri = f"{resolved_db.as_uri()}?mode=ro"
        src_conn = sqlite3.connect(src_uri, uri=True, timeout=10.0)
        dst_conn = sqlite3.connect(str(ephemeral_db), timeout=10.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            src_conn.close()

        try:
            tables = _inspect_table_names(dst_conn)
            if "workspace_credentials" in tables:
                _verify_encrypted_credentials(dst_conn)

            pruned_any = False
            for job_table in TRANSIENT_JOB_TABLES:
                if job_table in tables:
                    dst_conn.execute(f'DELETE FROM "{job_table}"')
                    pruned_any = True
            if pruned_any:
                dst_conn.commit()

            dump_text = "\n".join(dst_conn.iterdump()) + "\n"
        finally:
            dst_conn.close()

        _write_atomic_0600_text(sql_out_path, dump_text)
        return sql_out_path
    finally:
        for candidate in (
            ephemeral_db,
            Path(str(ephemeral_db) + "-wal"),
            Path(str(ephemeral_db) + "-shm"),
        ):
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass


def backup_data_repo(
    paths: cfg_mod.PerennotePaths,
    *,
    push: bool = True,
    message: str | None = None,
    include_media: bool = False,
) -> dict[str, Any]:
    paths.ensure_dirs()
    lock_path = paths.data_dir / ".backup.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            sql_path = paths.snapshots_dir / "db-dump.sql"
            dump_pruned_sql(paths.db_path, sql_path)

            if not (paths.data_dir / ".git").exists():
                return {
                    "ok": True,
                    "snapshot": str(sql_path.name),
                    "committed": False,
                    "pushed": False,
                    "include_media": bool(include_media),
                    "note": "Data directory is not a git repository; SQL snapshot written only.",
                }

            stage_candidates = [
                ".gitignore",
                "profile.json",
                "assets",
                "snapshots/db-dump.sql",
                "sent",
                "scheduled",
                "imports",
            ]
            if include_media:
                stage_candidates.append("media")

            existing = [p for p in stage_candidates if (paths.data_dir / p).exists()]
            if existing:
                add_args = ["add", "--", *existing, ":(exclude)*.key"]
                if not include_media:
                    add_args.extend([":(exclude)media", ":(exclude)media/**"])
                _git(paths.data_dir, *add_args)

            # Defense-in-depth: never commit any *.key file (or media/ when include_media=False).
            staged_paths = _git(
                paths.data_dir, "diff", "--cached", "--name-only"
            ).stdout.splitlines()
            forbidden_staged = [
                p
                for p in staged_paths
                if p.lower().endswith(".key")
                or (not include_media and (p == "media" or p.startswith("media/")))
            ]
            if forbidden_staged:
                has_head = (
                    _git(paths.data_dir, "rev-parse", "--verify", "HEAD", check=False).returncode
                    == 0
                )
                if has_head:
                    _git(paths.data_dir, "reset", "HEAD", "--", *forbidden_staged, check=False)
                else:
                    _git(paths.data_dir, "rm", "--cached", "-q", "--", *forbidden_staged, check=False)

            status = _git(paths.data_dir, "status", "--porcelain", "--untracked-files=no")
            committed = False
            commit_sha = ""
            if status.stdout.strip():
                ts = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                msg = message or f"Perennote backup ({ts})"
                _git(paths.data_dir, "commit", "-m", msg)
                committed = True
                commit_sha = _git(paths.data_dir, "rev-parse", "--short", "HEAD").stdout.strip()

            pushed = False
            push_note = ""
            if push:
                remotes = _git(paths.data_dir, "remote").stdout.strip()
                if remotes:
                    res = _git(paths.data_dir, "push", check=False)
                    if res.returncode == 0:
                        pushed = True
                    else:
                        push_note = (res.stderr or res.stdout).strip()
                else:
                    push_note = "No git remote configured."

            return {
                "ok": True,
                "snapshot": "snapshots/db-dump.sql",
                "committed": committed,
                "commit": commit_sha,
                "pushed": pushed,
                "include_media": bool(include_media),
                "note": push_note,
            }
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
