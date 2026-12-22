"""Off-site Git backup and restore for the private Perennote data repository."""

from __future__ import annotations

import fcntl
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config as cfg_mod
from . import db as db_mod


def _git(data_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(data_dir), *args],
        text=True,
        capture_output=True,
        check=check,
    )


def backup_data_repo(
    paths: cfg_mod.PerennotePaths,
    *,
    push: bool = True,
    message: str | None = None,
) -> dict[str, Any]:
    paths.ensure_dirs()
    lock_path = paths.data_dir / ".backup.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            sql_path = paths.snapshots_dir / "db-dump.sql"
            db_mod.dump_sql(paths.db_path, sql_path)

            if not (paths.data_dir / ".git").exists():
                return {
                    "ok": True,
                    "snapshot": str(sql_path.name),
                    "committed": False,
                    "pushed": False,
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
            existing = [p for p in stage_candidates if (paths.data_dir / p).exists()]
            if existing:
                _git(paths.data_dir, "add", "--", *existing)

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
                "note": push_note,
            }
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
