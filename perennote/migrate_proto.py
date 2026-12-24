"""Atomic one-time migrator from the Perennote prototype SQLite DB and ``profile.json``.

Reads the prototype schema (``perennote/db.py::SCHEMA_SQL``) and optional
``profile.json`` (falling back to ``perennote/config.py::DEFAULT_PROFILE``) and
writes all records into a Perennote v1.0.0 SQLAlchemy/Alembic database inside a
single atomic transaction via ``open_system_session``.
"""

from __future__ import annotations

import copy
import email.utils
import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, delete, func, inspect, select

from . import config as cfg_mod
from .db_session import create_db_engine, open_system_session
from .models import (
    ALL_TABLES,
    VALID_DECISIONS,
    VALID_SCHEDULED_JOB_STATUSES,
    BackgroundJob,
    Campaign,
    CampaignItem,
    CardDraft,
    DirectoryEntry,
    GenerationJob,
    Household,
    Interaction,
    InteractionParticipant,
    LLMBackend,
    MediaAsset,
    OccasionDate,
    Person,
    PersonChannel,
    ScheduledJob,
    SentMessage,
    Signer,
    SignerGroup,
    SignerGroupMember,
    SocialPost,
    UserMembership,
    Workspace,
    WorkspaceCredential,
    utc_now,
)

REQUIRED_PROTO_TABLES = ("contacts", "directory", "drafts", "scheduled_jobs", "sent_messages")

# Delete order that respects every composite ON DELETE RESTRICT foreign key.
_REVERSE_DELETE_MODELS = (
    InteractionParticipant,
    Interaction,
    SentMessage,
    SocialPost,
    ScheduledJob,
    GenerationJob,
    BackgroundJob,
    CardDraft,
    CampaignItem,
    Campaign,
    LLMBackend,
    WorkspaceCredential,
    SignerGroupMember,
    Signer,
    SignerGroup,
    MediaAsset,
    OccasionDate,
    DirectoryEntry,
    PersonChannel,
    Person,
    Household,
    UserMembership,
    Workspace,
)

_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}


class MigrationError(RuntimeError):
    """Base error raised when prototype migration cannot proceed."""


class TargetNotEmptyError(MigrationError):
    """Raised when the target database already contains data and ``--overwrite`` was not passed."""


def _slugify(raw: str, *, fallback: str = "personal") -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")
    return cleaned[:96] if cleaned else fallback


def _parse_timestamp(raw: str | None, *, fallback: datetime | None = None) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return fallback
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(candidate)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", text)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
        except ValueError:
            pass
    return fallback


def _parse_date_parts(raw: str | None) -> tuple[int | None, int | None, int | None]:
    """Parse ``(year, month, day)`` from common prototype date formats without failing."""
    text = str(raw or "").strip()
    if not text:
        return None, None, None

    # ISO YYYY-MM-DD
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s].*)?$", text)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return year, month, day

    # Partial MM-DD or MM/DD
    m = re.match(r"^(\d{1,2})[-/](\d{1,2})$", text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return None, month, day

    # US MM/DD/YYYY
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", text)
    if m:
        month, day, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return year, month, day

    # Month name DD[, YYYY]
    m = re.match(r"^([A-Za-z]+)\.?\s+(\d{1,2})(?:,?\s+(\d{4}))?$", text)
    if m:
        month = _MONTH_NAMES.get(m.group(1).lower())
        day = int(m.group(2))
        year = int(m.group(3)) if m.group(3) else None
        if month is not None and 1 <= day <= 31:
            return year, month, day

    return None, None, None


def _normalize_json_text(raw: str | None, *, default_obj: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return json.dumps(default_obj, ensure_ascii=False)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return json.dumps(default_obj, ensure_ascii=False)
    return json.dumps(parsed, ensure_ascii=False)


def _extract_addresses(raw: str | None) -> list[tuple[str, str]]:
    text = str(raw or "").strip()
    if not text:
        return []
    pairs = email.utils.getaddresses([text])
    out: list[tuple[str, str]] = []
    for display_name, addr in pairs:
        addr_clean = addr.strip()
        if addr_clean:
            out.append((display_name.strip(), addr_clean))
    return out


def _load_prototype_profile(source_db: Path, source_profile: Path | None) -> tuple[dict[str, Any], Path | None]:
    merged = copy.deepcopy(cfg_mod.DEFAULT_PROFILE)
    candidate: Path | None = None
    if source_profile is not None:
        candidate = source_profile
    else:
        sibling = source_db.parent.parent / "profile.json"
        if sibling.is_file():
            candidate = sibling

    if candidate is not None and candidate.is_file():
        loaded = json.loads(candidate.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise MigrationError(f"Profile JSON must be an object: {candidate}")
        merged.update(loaded)
        if isinstance(loaded.get("footers"), dict):
            merged["footers"] = loaded["footers"]
        return merged, candidate.parent

    return merged, source_db.parent.parent


def _read_prototype_sqlite(source_db: Path) -> dict[str, list[dict[str, Any]]]:
    if not source_db.is_file():
        raise FileNotFoundError(f"Prototype SQLite database not found: {source_db}")
    uri = f"file:{source_db.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        existing_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        missing = [t for t in REQUIRED_PROTO_TABLES if t not in existing_tables]
        if missing:
            raise MigrationError(
                f"Source database is missing required prototype table(s): {', '.join(missing)}"
            )
        return {
            "contacts": [dict(r) for r in conn.execute("SELECT * FROM contacts ORDER BY sort_order ASC, id ASC").fetchall()],
            "directory": [dict(r) for r in conn.execute("SELECT * FROM directory ORDER BY id ASC").fetchall()],
            "drafts": [dict(r) for r in conn.execute("SELECT * FROM drafts ORDER BY slug ASC").fetchall()],
            "scheduled_jobs": [dict(r) for r in conn.execute("SELECT * FROM scheduled_jobs ORDER BY created_at ASC, id ASC").fetchall()],
            "sent_messages": [dict(r) for r in conn.execute("SELECT * FROM sent_messages ORDER BY id ASC").fetchall()],
        }
    finally:
        conn.close()


def _resolve_signature_asset(
    profile: dict[str, Any],
    base_dir: Path | None,
) -> dict[str, Any] | None:
    rel = str(profile.get("signature_png") or "").strip()
    if not rel or base_dir is None:
        return None
    root = base_dir.resolve()
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    raw = candidate.read_bytes()
    return {
        "blob_key": rel.replace("\\", "/"),
        "content_type": "image/png",
        "byte_size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "original_filename": candidate.name,
    }


def _run_alembic_upgrade_head(database_url: str) -> None:
    migrations_dir = Path(__file__).resolve().parent / "migrations"
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(migrations_dir))
    cfg.set_main_option("sqlalchemy.url", database_url)
    alembic_command.upgrade(cfg, "head")


def _inspect_existing_target(engine: Engine) -> tuple[int, list[str]]:
    insp = inspect(engine)
    existing = set(insp.get_table_names())
    known_tables = set(ALL_TABLES) | {"alembic_version"}
    unexpected_tables = sorted(
        t for t in existing if t not in known_tables and not t.startswith("sqlite_")
    )
    present_v1_tables = [t for t in ALL_TABLES if t in existing]
    if not present_v1_tables:
        return 0, unexpected_tables
    total = 0
    with open_system_session(engine, reason="migrate-proto-preflight") as session:
        for model in _REVERSE_DELETE_MODELS:
            if model.__tablename__ in existing:
                total += int(session.scalar(select(func.count()).select_from(model)) or 0)
    return total, unexpected_tables


def migrate_prototype(
    source_db: Path,
    *,
    source_profile: Path | None = None,
    target_db: Path | None = None,
    target_url: str | None = None,
    workspace_name: str | None = None,
    overwrite: bool = False,
    _after_populate_hook: Callable[[Any], None] | None = None,
) -> dict[str, Any]:
    """Atomically migrate a prototype SQLite DB and ``profile.json`` into a v1.0.0 database."""
    if target_db is not None and target_url is not None:
        raise ValueError("Specify either target_db or target_url, not both.")
    if target_db is None and not target_url:
        raise ValueError("Either target_db or target_url is required.")

    src_db_path = Path(source_db).expanduser().resolve()
    src_profile_path = Path(source_profile).expanduser().resolve() if source_profile else None

    proto_data = _read_prototype_sqlite(src_db_path)
    profile, profile_base_dir = _load_prototype_profile(src_db_path, src_profile_path)
    sig_asset_meta = _resolve_signature_asset(profile, profile_base_dir)

    target_db_path: Path | None = None
    target_existed_before = False
    if target_db is not None:
        target_db_path = Path(target_db).expanduser().resolve()
        if target_db_path == src_db_path:
            raise MigrationError("Target database path must differ from source prototype database.")
        target_existed_before = target_db_path.exists()
        target_db_path.parent.mkdir(parents=True, exist_ok=True)
        resolved_url = f"sqlite:///{target_db_path}"
    else:
        resolved_url = str(target_url).strip()

    # Check non-empty BEFORE running Alembic so a refused run performs zero mutation.
    if target_db_path is None or target_existed_before:
        preflight_engine = create_db_engine(resolved_url)
        try:
            existing_rows, unexpected_tables = _inspect_existing_target(preflight_engine)
        finally:
            preflight_engine.dispose()
        if unexpected_tables and not overwrite:
            raise TargetNotEmptyError(
                f"Target database contains unexpected non-v1 table(s): {', '.join(unexpected_tables)}; "
                "refusing to mutate an unrelated database without --overwrite."
            )
        if existing_rows > 0 and not overwrite:
            raise TargetNotEmptyError(
                f"Target database already contains {existing_rows} row(s); "
                "pass --overwrite to replace existing records atomically."
            )

    _run_alembic_upgrade_head(resolved_url)
    if target_db_path is not None and not target_existed_before and target_db_path.exists():
        try:
            os.chmod(target_db_path, 0o600)
        except OSError:
            pass

    now = utc_now()
    engine = create_db_engine(resolved_url)
    stats: dict[str, Any] = {
        "workspace_id": "",
        "people": 0,
        "orphan_people_created": 0,
        "person_channels": 0,
        "occasion_dates": 0,
        "directory_entries": 0,
        "campaigns": 0,
        "campaign_items": 0,
        "signers": 0,
        "signer_groups": 0,
        "signer_group_members": 0,
        "media_assets": 0,
        "card_drafts": 0,
        "scheduled_jobs": 0,
        "sent_messages": 0,
        "interactions": 0,
        "interaction_participants": 0,
    }

    try:
        with open_system_session(engine, reason="migrate-proto") as session:
            # Re-verify emptiness inside the atomic transaction.
            existing_in_tx = 0
            for model in _REVERSE_DELETE_MODELS:
                existing_in_tx += int(session.scalar(select(func.count()).select_from(model)) or 0)
            if existing_in_tx > 0:
                if not overwrite:
                    raise TargetNotEmptyError(
                        f"Target database already contains {existing_in_tx} row(s); "
                        "pass --overwrite to replace existing records atomically."
                    )
                for model in _REVERSE_DELETE_MODELS:
                    session.execute(delete(model))
                session.flush()

            # 1. Workspace & owner membership
            ws_name = (
                (workspace_name or "").strip()
                or str(profile.get("from_name") or "").strip()
                or "Personal"
            )
            ws_id = "ws-default"
            ws = Workspace(
                id=ws_id,
                name=ws_name,
                slug=_slugify(ws_name, fallback="default"),
                from_name=str(profile.get("from_name") or "").strip(),
                from_email=str(profile.get("from_email") or "").strip(),
                default_bcc_email=str(profile.get("default_bcc_email") or "").strip(),
                location=str(profile.get("location") or "").strip(),
                default_footer_key=str(profile.get("default_footer") or "personal").strip() or "personal",
                writing_style_md="",
                settings_json=json.dumps(
                    {
                        "migrated_from_prototype": True,
                        "signature_png": str(profile.get("signature_png") or ""),
                        "footers": profile.get("footers") or {},
                    },
                    ensure_ascii=False,
                ),
                created_at=now,
                updated_at=now,
            )
            session.add(ws)
            session.flush()
            stats["workspace_id"] = ws.id

            owner_email = ws.from_email or "owner@example.com"
            session.add(
                UserMembership(
                    id="member-owner",
                    workspace_id=ws.id,
                    user_id=owner_email,
                    email=owner_email,
                    display_name=ws.from_name or ws.name,
                    role="owner",
                    is_instance_admin=True,
                    status="active",
                    created_at=now,
                    updated_at=now,
                )
            )

            # 2. Optional signature MediaAsset + Signer + SignerGroups + SignerGroupMembers
            sig_media_id: str | None = None
            if sig_asset_meta is not None:
                sig_asset = MediaAsset(
                    id="asset-profile-signature",
                    workspace_id=ws.id,
                    asset_kind="signature",
                    blob_key=sig_asset_meta["blob_key"],
                    content_type=sig_asset_meta["content_type"],
                    byte_size=sig_asset_meta["byte_size"],
                    sha256=sig_asset_meta["sha256"],
                    original_filename=sig_asset_meta["original_filename"],
                    alt_text=f"Signature for {profile.get('signature_name') or ws.from_name}",
                    created_at=now,
                    updated_at=now,
                )
                session.add(sig_asset)
                session.flush()
                sig_media_id = sig_asset.id
                stats["media_assets"] += 1

            primary_signer = Signer(
                id="signer-primary",
                workspace_id=ws.id,
                display_name=ws.from_name or ws.name,
                signature_name=str(profile.get("signature_name") or ws.from_name or ws.name).strip(),
                email=ws.from_email,
                signature_media_asset_id=sig_media_id,
                created_at=now,
                updated_at=now,
            )
            session.add(primary_signer)
            session.flush()
            stats["signers"] += 1

            raw_footers = profile.get("footers")
            footers_dict: dict[str, Any] = (
                raw_footers if isinstance(raw_footers, dict) and raw_footers else {"personal": {"label": "Personal"}}
            )
            default_footer_key = ws.default_footer_key
            signer_groups_by_style: dict[str, SignerGroup] = {}
            default_signer_group: SignerGroup | None = None

            for f_key, f_val in footers_dict.items():
                f_obj = f_val if isinstance(f_val, dict) else {}
                sg = SignerGroup(
                    id=f"sg-{_slugify(str(f_key), fallback='default')}",
                    workspace_id=ws.id,
                    name=str(f_obj.get("label") or f_key).strip() or str(f_key),
                    slug=str(f_key).strip(),
                    closing_default="Warmly,",
                    non_signing_names_json="[]",
                    footer_style=str(f_key).strip(),
                    footer_name=str(f_obj.get("name") or "").strip(),
                    footer_lines_json=json.dumps(f_obj.get("lines") or [], ensure_ascii=False),
                    footer_links_json=json.dumps(f_obj.get("links") or [], ensure_ascii=False),
                    style_notes_md="",
                    is_default=(str(f_key).strip() == default_footer_key),
                    created_at=now,
                    updated_at=now,
                )
                session.add(sg)
                session.flush()
                stats["signer_groups"] += 1
                signer_groups_by_style[sg.footer_style] = sg
                if sg.is_default or default_signer_group is None:
                    default_signer_group = sg

                sgm = SignerGroupMember(
                    id=f"sgm-{sg.id}-{primary_signer.id}",
                    workspace_id=ws.id,
                    signer_group_id=sg.id,
                    signer_id=primary_signer.id,
                    position=0,
                    created_at=now,
                )
                session.add(sgm)
                stats["signer_group_members"] += 1

            session.flush()

            # 3. Initial campaign for migrated prototype contacts
            initial_campaign = Campaign(
                id="campaign-prototype-import",
                workspace_id=ws.id,
                name="Imported Prototype Campaign",
                occasion_type="holiday",
                description="Migrated from Perennote prototype contacts table.",
                status="active",
                default_template="holiday-classic",
                created_at=now,
                updated_at=now,
            )
            session.add(initial_campaign)
            session.flush()
            stats["campaigns"] += 1

            # 4. Contacts -> people, person_channels, occasion_dates, campaign_items
            people_by_id: dict[str, Person] = {}
            person_id_by_email: dict[str, str] = {}
            campaign_item_by_person_id: dict[str, CampaignItem] = {}

            for idx, crow in enumerate(proto_data["contacts"], start=1):
                cid = str(crow["id"]).strip()
                created_ts = _parse_timestamp(crow.get("created_at"), fallback=now) or now
                updated_ts = _parse_timestamp(crow.get("updated_at"), fallback=created_ts) or now
                sent_on_raw = str(crow.get("sent_on") or "").strip()
                last_contacted = _parse_timestamp(sent_on_raw, fallback=None)

                person = Person(
                    id=cid,
                    workspace_id=ws.id,
                    household_id=None,
                    name=str(crow.get("name") or "").strip(),
                    salutation_name=str(crow.get("salutation_name") or "").strip(),
                    circle=str(crow.get("circle") or "").strip(),
                    history=str(crow.get("history") or ""),
                    private_notes=str(crow.get("private_notes") or ""),
                    private_notes_url=str(crow.get("private_notes_url") or ""),
                    followup_plan=str(crow.get("followup_plan") or ""),
                    geography=str(crow.get("geography") or ""),
                    affiliation=str(crow.get("affiliation") or ""),
                    position=str(crow.get("position") or ""),
                    address_source=str(crow.get("address_source") or ""),
                    address_source_url=str(crow.get("address_source_url") or ""),
                    evidence=str(crow.get("evidence") or ""),
                    evidence_url=str(crow.get("evidence_url") or ""),
                    connected_date=str(crow.get("connected_date") or ""),
                    latest_sample=str(crow.get("latest_sample") or ""),
                    keep_in_touch_days=None,
                    last_contacted_at=last_contacted,
                    extra_links_json=_normalize_json_text(crow.get("extra_links_json"), default_obj={}),
                    extra_comments_json=_normalize_json_text(
                        crow.get("extra_comments_json"), default_obj={}
                    ),
                    sort_order=int(crow.get("sort_order") if crow.get("sort_order") is not None else idx),
                    is_placeholder=False,
                    created_at=created_ts,
                    updated_at=updated_ts,
                )
                session.add(person)
                session.flush()
                people_by_id[person.id] = person
                stats["people"] += 1

                email_val = str(crow.get("email") or "").strip()
                if email_val:
                    session.add(
                        PersonChannel(
                            id=f"ch-{cid}-email",
                            workspace_id=ws.id,
                            person_id=person.id,
                            channel_type="email",
                            label="primary",
                            value=email_val,
                            is_primary=True,
                            verified=bool(crow.get("email_verified")),
                            source=str(crow.get("address_source") or "").strip(),
                            created_at=created_ts,
                            updated_at=updated_ts,
                        )
                    )
                    stats["person_channels"] += 1
                    person_id_by_email.setdefault(email_val.lower(), person.id)

                gmail_val = str(crow.get("gmail_url") or "").strip()
                if gmail_val:
                    session.add(
                        PersonChannel(
                            id=f"ch-{cid}-gmail",
                            workspace_id=ws.id,
                            person_id=person.id,
                            channel_type="gmail",
                            label="gmail",
                            value=gmail_val,
                            is_primary=False,
                            verified=False,
                            source="prototype",
                            created_at=created_ts,
                            updated_at=updated_ts,
                        )
                    )
                    stats["person_channels"] += 1

                linkedin_val = str(crow.get("linkedin_url") or "").strip()
                if linkedin_val:
                    session.add(
                        PersonChannel(
                            id=f"ch-{cid}-linkedin",
                            workspace_id=ws.id,
                            person_id=person.id,
                            channel_type="linkedin",
                            label="linkedin",
                            value=linkedin_val,
                            is_primary=False,
                            verified=False,
                            source="prototype",
                            created_at=created_ts,
                            updated_at=updated_ts,
                        )
                    )
                    stats["person_channels"] += 1

                birthday_raw = str(crow.get("birthday") or "").strip()
                if birthday_raw:
                    by, bm, bd = _parse_date_parts(birthday_raw)
                    session.add(
                        OccasionDate(
                            id=f"occ-{cid}-birthday",
                            workspace_id=ws.id,
                            person_id=person.id,
                            occasion_type="birthday",
                            label="Birthday",
                            raw_date=birthday_raw,
                            year=by,
                            month=bm,
                            day=bd,
                            recurrence="annual",
                            notes="",
                            created_at=created_ts,
                            updated_at=updated_ts,
                        )
                    )
                    stats["occasion_dates"] += 1

                followup_raw = str(crow.get("follow_up_date") or "").strip()
                if followup_raw:
                    fy, fm, fd = _parse_date_parts(followup_raw)
                    session.add(
                        OccasionDate(
                            id=f"occ-{cid}-follow-up",
                            workspace_id=ws.id,
                            person_id=person.id,
                            occasion_type="follow_up",
                            label="Follow-up",
                            raw_date=followup_raw,
                            year=fy,
                            month=fm,
                            day=fd,
                            recurrence="none",
                            notes="",
                            created_at=created_ts,
                            updated_at=updated_ts,
                        )
                    )
                    stats["occasion_dates"] += 1

                raw_decision = str(crow.get("decision") or "Review").strip() or "Review"
                if raw_decision not in VALID_DECISIONS:
                    raw_decision = "Review"
                c_item = CampaignItem(
                    id=f"ci-{cid}",
                    workspace_id=ws.id,
                    campaign_id=initial_campaign.id,
                    person_id=person.id,
                    household_id=None,
                    wave=str(crow.get("wave") or "").strip(),
                    decision=raw_decision,
                    note_idea=str(crow.get("note_idea") or ""),
                    note_idea_comment=str(crow.get("note_idea_comment") or ""),
                    approved_detail=str(crow.get("approved_detail") or ""),
                    sent_on=sent_on_raw,
                    sort_order=int(crow.get("sort_order") if crow.get("sort_order") is not None else idx),
                    created_at=created_ts,
                    updated_at=updated_ts,
                )
                session.add(c_item)
                campaign_item_by_person_id[person.id] = c_item
                stats["campaign_items"] += 1

            session.flush()

            # 5. Directory -> directory_entries
            for drow in proto_data["directory"]:
                did = str(drow["id"]).strip()
                promoted_raw = str(drow.get("promoted_contact_id") or "").strip()
                promoted_pid = promoted_raw if promoted_raw in people_by_id else None
                d_updated = _parse_timestamp(drow.get("updated_at"), fallback=now) or now
                session.add(
                    DirectoryEntry(
                        id=did,
                        workspace_id=ws.id,
                        name=str(drow.get("name") or "").strip(),
                        status_at_import=str(drow.get("status_at_import") or ""),
                        organization=str(drow.get("organization") or ""),
                        role_at_export=str(drow.get("role_at_export") or ""),
                        connected_date=str(drow.get("connected_date") or ""),
                        messages_out_in=str(drow.get("messages_out_in") or ""),
                        endorsements=str(drow.get("endorsements") or ""),
                        linkedin_url=str(drow.get("linkedin_url") or ""),
                        export_email=str(drow.get("export_email") or ""),
                        promoted_person_id=promoted_pid,
                        extra_links_json="{}",
                        extra_comments_json="{}",
                        created_at=d_updated,
                        updated_at=d_updated,
                    )
                )
                stats["directory_entries"] += 1

            session.flush()

            # Helper for deterministic orphan draft resolution
            def _resolve_or_create_draft_target(
                contact_id_raw: str,
                to_addr_raw: str,
                slug_raw: str,
                ts: datetime,
            ) -> tuple[str, str | None]:
                cid = contact_id_raw.strip()
                if cid and cid in people_by_id:
                    linked_ci = campaign_item_by_person_id.get(cid)
                    return cid, (linked_ci.id if linked_ci is not None else None)

                parsed_addrs = _extract_addresses(to_addr_raw)
                for _disp, addr in parsed_addrs:
                    matched = person_id_by_email.get(addr.lower())
                    if matched:
                        return matched, None

                # Create a deterministic placeholder migrated person so card_drafts satisfies XOR.
                if parsed_addrs:
                    disp_name, primary_addr = parsed_addrs[0]
                    key_seed = f"email:{primary_addr.lower()}"
                    placeholder_name = disp_name or primary_addr
                else:
                    primary_addr = ""
                    key_seed = f"slug:{slug_raw}"
                    placeholder_name = f"Migrated Recipient ({slug_raw})"

                digest = hashlib.sha256(key_seed.encode("utf-8")).hexdigest()[:12]
                placeholder_id = f"MIGRATED-ORPHAN-{digest}"
                if placeholder_id not in people_by_id:
                    placeholder = Person(
                        id=placeholder_id,
                        workspace_id=ws.id,
                        household_id=None,
                        name=placeholder_name,
                        salutation_name=placeholder_name.split()[0] if placeholder_name else "",
                        circle="Migrated Orphans",
                        private_notes="Automatically created during prototype migration for an unlinked draft.",
                        is_placeholder=True,
                        created_at=ts,
                        updated_at=ts,
                    )
                    session.add(placeholder)
                    session.flush()
                    people_by_id[placeholder_id] = placeholder
                    stats["people"] += 1
                    stats["orphan_people_created"] += 1

                    if primary_addr:
                        session.add(
                            PersonChannel(
                                id=f"ch-{placeholder_id}-email",
                                workspace_id=ws.id,
                                person_id=placeholder_id,
                                channel_type="email",
                                label="primary",
                                value=primary_addr,
                                is_primary=True,
                                verified=False,
                                source="prototype-draft-migration",
                                created_at=ts,
                                updated_at=ts,
                            )
                        )
                        session.flush()
                        stats["person_channels"] += 1
                        person_id_by_email.setdefault(primary_addr.lower(), placeholder_id)

                return placeholder_id, None

            # 6. Drafts -> card_drafts
            draft_by_slug: dict[str, CardDraft] = {}
            for drow in proto_data["drafts"]:
                slug = str(drow["slug"]).strip()
                d_ts = _parse_timestamp(drow.get("updated_at"), fallback=now) or now
                to_addr = str(drow.get("to_addr") or "").strip()
                person_id, campaign_item_id = _resolve_or_create_draft_target(
                    str(drow.get("contact_id") or ""),
                    to_addr,
                    slug,
                    d_ts,
                )
                footer_style = str(drow.get("footer_style") or "personal").strip() or "personal"
                chosen_sg = signer_groups_by_style.get(footer_style) or default_signer_group

                draft = CardDraft(
                    id=f"draft-{slug}",
                    workspace_id=ws.id,
                    slug=slug,
                    campaign_item_id=campaign_item_id,
                    person_id=person_id,
                    household_id=None,
                    signer_group_id=chosen_sg.id if chosen_sg is not None else None,
                    photo_media_asset_id=None,
                    photo_layout="none",
                    photo_caption="",
                    occasion_type="holiday",
                    template=str(drow.get("template") or "holiday-classic").strip() or "holiday-classic",
                    to_addrs_json=json.dumps([to_addr] if to_addr else [], ensure_ascii=False),
                    subject=str(drow.get("subject") or ""),
                    title=str(drow.get("title") or ""),
                    subtitle=str(drow.get("subtitle") or ""),
                    salutation=str(drow.get("salutation") or ""),
                    paragraphs_json=_normalize_json_text(drow.get("paragraphs_json"), default_obj=[]),
                    closing=str(drow.get("closing") or "Warmly,"),
                    include_signature_image=bool(drow.get("include_signature_image", 1)),
                    footer_style=footer_style,
                    created_at=d_ts,
                    updated_at=d_ts,
                )
                session.add(draft)
                draft_by_slug[slug] = draft
                stats["card_drafts"] += 1

            session.flush()

            def _resolve_existing_person_id(
                contact_id_raw: str,
                draft_obj: CardDraft | None,
                to_addr_raw: str,
            ) -> str | None:
                cid = contact_id_raw.strip()
                if cid and cid in people_by_id:
                    return cid
                if draft_obj is not None and draft_obj.person_id is not None:
                    return draft_obj.person_id
                for _disp, addr in _extract_addresses(to_addr_raw):
                    matched = person_id_by_email.get(addr.lower())
                    if matched:
                        return matched
                return None

            # Track which scheduled jobs already have a corresponding sent_messages row
            sent_scheduled_ids = {
                str(srow.get("scheduled_id") or "").strip()
                for srow in proto_data["sent_messages"]
                if str(srow.get("scheduled_id") or "").strip()
            }

            # 7. Scheduled jobs -> scheduled_jobs (+ interactions when not already recorded by sent_messages)
            scheduled_by_id: dict[str, ScheduledJob] = {}
            for jrow in proto_data["scheduled_jobs"]:
                jid = str(jrow["id"]).strip()
                slug = str(jrow.get("slug") or "").strip()
                draft_obj = draft_by_slug.get(slug)
                to_addr = str(jrow.get("to_addr") or "").strip()
                person_id = _resolve_existing_person_id(
                    str(jrow.get("contact_id") or ""),
                    draft_obj,
                    to_addr,
                )
                status = str(jrow.get("status") or "scheduled").strip()
                if status not in VALID_SCHEDULED_JOB_STATUSES:
                    raise MigrationError(
                        f"Unsupported prototype scheduled_jobs status {status!r} on job {jid!r}."
                    )
                created_ts = _parse_timestamp(jrow.get("created_at"), fallback=now) or now
                send_at_ts = _parse_timestamp(jrow.get("send_at"), fallback=created_ts) or created_ts
                sending_started_ts = _parse_timestamp(jrow.get("sending_started_at"), fallback=None)
                sent_ts = _parse_timestamp(jrow.get("sent_at"), fallback=None)
                cancelled_ts = _parse_timestamp(jrow.get("cancelled_at"), fallback=None)

                sj = ScheduledJob(
                    id=jid,
                    workspace_id=ws.id,
                    card_draft_id=draft_obj.id if draft_obj is not None else None,
                    person_id=person_id,
                    household_id=None,
                    slug=slug,
                    status=status,
                    send_at=send_at_ts,
                    sending_started_at=sending_started_ts,
                    sent_at=sent_ts,
                    cancelled_at=cancelled_ts,
                    template=str(jrow.get("template") or ""),
                    from_email=str(jrow.get("from_email") or ""),
                    from_name=str(jrow.get("from_name") or ""),
                    to_addr=to_addr,
                    bcc_json=_normalize_json_text(jrow.get("bcc_json"), default_obj=[]),
                    subject=str(jrow.get("subject") or ""),
                    is_test=bool(jrow.get("is_test")),
                    eml_blob_key=str(jrow.get("eml_file") or ""),
                    sent_eml_blob_key=str(jrow.get("sent_eml_file") or ""),
                    note_json=_normalize_json_text(jrow.get("note_json"), default_obj={}),
                    error=str(jrow.get("error") or ""),
                    created_at=created_ts,
                    updated_at=sent_ts or cancelled_ts or sending_started_ts or created_ts,
                )
                session.add(sj)
                scheduled_by_id[sj.id] = sj
                stats["scheduled_jobs"] += 1

            session.flush()

            for sj in scheduled_by_id.values():
                if sj.id in sent_scheduled_ids:
                    continue
                ix = Interaction(
                    id=f"ix-sched-{sj.id}",
                    workspace_id=ws.id,
                    interaction_type="scheduled_email",
                    direction="outbound",
                    subject=sj.subject,
                    summary=f"Scheduled email ({sj.status})",
                    occurred_at=sj.send_at,
                    sent_message_id=None,
                    social_post_id=None,
                    scheduled_job_id=sj.id,
                    created_at=sj.created_at,
                    updated_at=sj.updated_at,
                )
                session.add(ix)
                session.flush()
                stats["interactions"] += 1
                if sj.person_id is not None:
                    session.add(
                        InteractionParticipant(
                            id=f"ixp-{ix.id}-{sj.person_id}",
                            workspace_id=ws.id,
                            interaction_id=ix.id,
                            person_id=sj.person_id,
                            role="recipient",
                            created_at=sj.created_at,
                        )
                    )
                    stats["interaction_participants"] += 1

            # 8. Sent messages -> sent_messages + interactions + interaction_participants
            for srow in proto_data["sent_messages"]:
                raw_sid = srow["id"]
                sm_id = f"sent-{raw_sid}"
                slug = str(srow.get("slug") or "").strip()
                draft_obj = draft_by_slug.get(slug)
                sched_raw = str(srow.get("scheduled_id") or "").strip()
                sched_obj = scheduled_by_id.get(sched_raw)
                to_addr = str(srow.get("to_addr") or "").strip()
                person_id = _resolve_existing_person_id(
                    str(srow.get("contact_id") or ""),
                    draft_obj,
                    to_addr,
                )
                if person_id is None and sched_obj is not None:
                    person_id = sched_obj.person_id

                sent_ts = _parse_timestamp(srow.get("sent_at"), fallback=now) or now
                status = str(srow.get("status") or "sent").strip() or "sent"
                is_test = bool(srow.get("is_test"))

                sm = SentMessage(
                    id=sm_id,
                    workspace_id=ws.id,
                    card_draft_id=draft_obj.id if draft_obj is not None else None,
                    scheduled_job_id=sched_obj.id if sched_obj is not None else None,
                    person_id=person_id,
                    household_id=None,
                    slug=slug,
                    template=str(srow.get("template") or ""),
                    from_email=str(srow.get("from_email") or ""),
                    to_addr=to_addr,
                    bcc_json=_normalize_json_text(srow.get("bcc_json"), default_obj=[]),
                    subject=str(srow.get("subject") or ""),
                    is_test=is_test,
                    status=status,
                    eml_blob_key=str(srow.get("eml_file") or ""),
                    archive_warning="",
                    error=str(srow.get("error") or ""),
                    sent_at=sent_ts,
                    created_at=sent_ts,
                    updated_at=sent_ts,
                )
                session.add(sm)
                session.flush()
                stats["sent_messages"] += 1

                ix = Interaction(
                    id=f"ix-sent-{raw_sid}",
                    workspace_id=ws.id,
                    interaction_type="email",
                    direction="outbound",
                    subject=sm.subject,
                    summary=f"Email ({status}{', test' if is_test else ''})",
                    occurred_at=sent_ts,
                    sent_message_id=sm.id,
                    social_post_id=None,
                    scheduled_job_id=sm.scheduled_job_id,
                    created_at=sent_ts,
                    updated_at=sent_ts,
                )
                session.add(ix)
                session.flush()
                stats["interactions"] += 1

                if person_id is not None:
                    session.add(
                        InteractionParticipant(
                            id=f"ixp-{ix.id}-{person_id}",
                            workspace_id=ws.id,
                            interaction_id=ix.id,
                            person_id=person_id,
                            role="recipient",
                            created_at=sent_ts,
                        )
                    )
                    stats["interaction_participants"] += 1

                    if not is_test and status == "sent":
                        target_person = people_by_id[person_id]
                        if (
                            target_person.last_contacted_at is None
                            or sent_ts > target_person.last_contacted_at
                        ):
                            target_person.last_contacted_at = sent_ts

            session.flush()

            if _after_populate_hook is not None:
                _after_populate_hook(session)

            session.commit()
    except Exception:
        raise
    finally:
        engine.dispose()

    return stats
