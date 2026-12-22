"""Configuration and private data-directory resolution for Perennote."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_DIR = PACKAGE_DIR.parent
ASSETS_DIR = PACKAGE_DIR / "assets"
TEMPLATES_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"

DEFAULT_SMTP_ENV = Path.home() / ".config" / "perennote" / "smtp.env"

DEFAULT_PROFILE: dict[str, Any] = {
    "from_name": "Your Name",
    "from_email": "you@example.com",
    "default_bcc_email": "",
    "location": "Your City",
    "signature_name": "Your Name",
    "signature_png": "assets/signature.png",
    "default_footer": "personal",
    "footers": {
        "personal": {
            "label": "Personal",
            "name": "Your Name",
            "lines": [],
            "links": [
                {
                    "label": "you@example.com",
                    "href": "mailto:you@example.com",
                    "underline": False,
                }
            ],
        },
        "none": {
            "label": "None (signature image only)",
            "name": "",
            "lines": [],
            "links": [],
        },
    },
}


@dataclass(frozen=True)
class PerennotePaths:
    data_dir: Path
    db_path: Path
    sent_dir: Path
    scheduled_dir: Path
    snapshots_dir: Path
    profile_path: Path
    smtp_env_path: Path | None
    templates_dir: Path = TEMPLATES_DIR
    assets_dir: Path = ASSETS_DIR

    @classmethod
    def from_data_dir(
        cls,
        data_dir: Path | str | None = None,
        *,
        smtp_env_path: Path | None = None,
        templates_dir: Path = TEMPLATES_DIR,
        assets_dir: Path = ASSETS_DIR,
    ) -> "PerennotePaths":
        raw = data_dir or os.environ.get("PERENNOTE_DATA_DIR") or str(REPO_DIR / "data")
        base = Path(raw).expanduser().resolve()
        env_override = os.environ.get("PERENNOTE_SMTP_ENV")
        resolved_smtp = (
            smtp_env_path
            if smtp_env_path is not None
            else (Path(env_override).expanduser() if env_override else DEFAULT_SMTP_ENV)
        )
        return cls(
            data_dir=base,
            db_path=base / "db" / "perennote.db",
            sent_dir=base / "sent",
            scheduled_dir=base / "scheduled",
            snapshots_dir=base / "snapshots",
            profile_path=base / "profile.json",
            smtp_env_path=resolved_smtp,
            templates_dir=templates_dir,
            assets_dir=assets_dir,
        )

    def ensure_dirs(self) -> None:
        for d in (
            self.data_dir,
            self.db_path.parent,
            self.sent_dir,
            self.scheduled_dir,
            self.snapshots_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


def load_profile(paths: PerennotePaths) -> dict[str, Any]:
    merged = json.loads(json.dumps(DEFAULT_PROFILE))
    if paths.profile_path.is_file():
        try:
            loaded = json.loads(paths.profile_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                merged.update(loaded)
                if isinstance(loaded.get("footers"), dict):
                    merged["footers"] = loaded["footers"]
        except (OSError, json.JSONDecodeError):
            pass
    if os.environ.get("PERENNOTE_FROM_EMAIL"):
        merged["from_email"] = os.environ["PERENNOTE_FROM_EMAIL"].strip()
    if os.environ.get("PERENNOTE_FROM_NAME"):
        merged["from_name"] = os.environ["PERENNOTE_FROM_NAME"].strip()
    if os.environ.get("PERENNOTE_BCC_EMAIL") is not None:
        merged["default_bcc_email"] = os.environ["PERENNOTE_BCC_EMAIL"].strip()
    return merged


def resolve_signature_png(paths: PerennotePaths, profile: dict[str, Any]) -> Path | None:
    rel = str(profile.get("signature_png") or "").strip()
    if not rel:
        return None
    candidate = (paths.data_dir / rel).resolve()
    try:
        candidate.relative_to(paths.data_dir)
    except ValueError:
        return None
    return candidate if candidate.is_file() else None
