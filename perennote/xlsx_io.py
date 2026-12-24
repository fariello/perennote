"""Lossless Excel (.xlsx) import and export for Perennote (preserving hyperlinks and comments).

Supports both the Perennote v1.0.0 ``WorkspaceScopedSession`` ORM model
(``People``, ``Directory``, and ``Sent History`` sheets with multiple typed
``person_channels``, ``occasion_dates``, hyperlinks, and ``openpyxl`` cell
comments) and legacy prototype ``Path``-based SQLite databases until Milestone 1c
replaces the prototype runtime.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, overload

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from . import db as db_mod
from .db_session import WorkspaceScopedSession
from .models import (
    VALID_OCCASION_TYPES,
    VALID_RECURRENCES,
    DirectoryEntry,
    OccasionDate,
    Person,
    PersonChannel,
    SentMessage,
    utc_now,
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

_PEOPLE_BASE_HEADERS: list[str] = [
    "ID",
    "Contact",
    "Dear…",
    "Circle",
    "Email",
    "Email Verified",
    "Gmail",
    "LinkedIn",
    "Channels",
    "Birthday",
    "Follow up",
    "Occasions",
    "History together",
    "Private notes",
    "Follow-up plan (private)",
    "Address source",
    "Geography",
    "Affiliation",
    "Position",
    "Evidence",
    "Connected",
    "Latest sample",
    "Keep in touch (days)",
    "Last contacted (UTC)",
    "Placeholder",
    "Sort order",
]

_DIRECTORY_BASE_HEADERS: list[str] = [
    "ID",
    "Contact",
    "Status at import",
    "Organization",
    "Role at export",
    "Connected",
    "Messages out / in",
    "Endorsed you / by you",
    "Profile",
    "Export email to check",
    "Promoted Person ID",
]

_PEOPLE_KNOWN_LINK_HEADER_KEYS = frozenset(
    {
        "address source",
        "private notes",
        "evidence",
        "gmail",
        "email record",
        "linkedin",
        "profile",
    }
)
_DIRECTORY_KNOWN_LINK_HEADER_KEYS = frozenset({"profile", "linkedin"})


def _require_openpyxl():
    try:
        import openpyxl  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "openpyxl is required for .xlsx import/export (install python3-openpyxl or pip install openpyxl)."
        ) from exc
    return openpyxl


def _cell_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.isoformat() if (val.hour or val.minute or val.second) else val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    return str(val).strip()


def _cell_link(cell: Any) -> str:
    hl = getattr(cell, "hyperlink", None)
    if not hl:
        return ""
    return str(getattr(hl, "target", "") or "").strip()


def _cell_comment(cell: Any) -> str:
    cm = getattr(cell, "comment", None)
    if not cm:
        return ""
    return str(getattr(cm, "text", "") or "").strip()


def _parse_json_dict(raw: str | None) -> dict[str, str]:
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in parsed.items():
        ks = str(k).strip()
        vs = str(v).strip()
        if ks and vs:
            out[ks] = vs
    return out


def _parse_json_list(raw: str | None) -> list[dict[str, Any]] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, list):
        return None
    return [item for item in parsed if isinstance(item, dict)]


def _parse_optional_int(raw: str) -> int | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        try:
            return int(float(cleaned))
        except ValueError:
            return None


def _parse_bool_flag(raw: str) -> bool:
    return raw.strip().lower() in ("1", "true", "yes", "y")


def _parse_timestamp(raw: str | None) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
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
    return None


def _parse_date_parts(raw: str | None) -> tuple[int | None, int | None, int | None]:
    text = str(raw or "").strip()
    if not text:
        return None, None, None

    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s].*)?$", text)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return year, month, day

    m = re.match(r"^(\d{1,2})[-/](\d{1,2})$", text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return None, month, day

    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", text)
    if m:
        month, day, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return year, month, day

    m = re.match(r"^([A-Za-z]+)\.?\s+(\d{1,2})(?:,?\s+(\d{4}))?$", text)
    if m:
        month = _MONTH_NAMES.get(m.group(1).lower())
        day = int(m.group(2))
        year = int(m.group(3)) if m.group(3) else None
        if month is not None and 1 <= day <= 31:
            return year, month, day

    return None, None, None


def _find_header_row(ws: Any, expected_first_col_headers: tuple[str, ...]) -> tuple[int, dict[str, int]]:
    for r in range(1, min(15, ws.max_row + 1)):
        row_map: dict[str, int] = {}
        for c in range(1, ws.max_column + 1):
            v = _cell_str(ws.cell(r, c).value)
            if v:
                row_map[v.lower()] = c
        if any(h in row_map for h in expected_first_col_headers):
            return r, row_map
    raise ValueError(f"Could not find header row in sheet {ws.title!r}")


def _set_cell_hyperlink(cell: Any, url: str) -> None:
    clean_url = url.strip()
    if not clean_url:
        return
    if cell.value is None or str(cell.value) == "":
        cell.value = clean_url
    cell.hyperlink = clean_url


def _set_cell_comment(cell: Any, text: str, comment_cls: Any) -> None:
    clean = text.strip()
    if not clean:
        return
    cell.comment = comment_cls(clean, "Perennote")


# ---------------------------------------------------------------------------
# Perennote v1.0.0 workspace-scoped import / export
# ---------------------------------------------------------------------------


def _scoped_import_id(workspace_id: str, kind: str, raw_id: str) -> str:
    """Return a deterministic workspace-scoped primary key <= 128 chars."""
    digest = hashlib.sha256(
        f"{workspace_id}\0{kind}\0{raw_id}".encode("utf-8")
    ).hexdigest()[:24]
    return f"imp-{kind}-{digest}"


def _default_row_id(workspace_id: str, kind: str, suffix: str) -> str:
    candidate = f"{workspace_id}-{suffix}"
    if len(candidate) <= 128:
        return candidate
    return _scoped_import_id(workspace_id, kind, suffix)


def _insert_with_id_candidates(
    session: WorkspaceScopedSession,
    candidate_ids: list[str],
    build_row: Any,
) -> Any:
    """Insert a row using the first candidate primary key that does not collide globally.

    Uses a savepoint (``begin_nested()``) so a global primary-key collision with another
    workspace never aborts the enclosing transaction and never performs a cross-tenant read.
    """
    last_exc: IntegrityError | None = None
    for candidate_id in candidate_ids:
        row = build_row(candidate_id)
        try:
            with session.begin_nested():
                session.add(row)
                session.flush()
            return row
        except IntegrityError as exc:
            last_exc = exc
            if row in session:
                session.expunge(row)
    assert last_exc is not None
    raise last_exc


def import_workspace_workbook(
    xlsx_path: Path | str,
    session: WorkspaceScopedSession,
    *,
    overwrite_existing: bool = False,
    commit: bool = True,
    scope_new_ids: bool = False,
) -> dict[str, int]:
    """Import ``People`` (or legacy ``Contacts``) and ``Directory`` sheets into a v1.0.0 workspace."""
    openpyxl = _require_openpyxl()
    wb = openpyxl.load_workbook(str(Path(xlsx_path)), read_only=False, data_only=True)
    now = utc_now()

    stats: dict[str, int] = {
        "people_imported": 0,
        "people_updated": 0,
        "people_skipped": 0,
        "channels_imported": 0,
        "occasions_imported": 0,
        "directory_imported": 0,
        "directory_updated": 0,
        "directory_skipped": 0,
        "links_preserved": 0,
        "comments_preserved": 0,
    }

    try:
        person_id_map: dict[str, str] = {}
        people_sheet_name: str | None = None
        if "People" in wb.sheetnames:
            people_sheet_name = "People"
        elif "Contacts" in wb.sheetnames:
            people_sheet_name = "Contacts"

        if people_sheet_name is not None:
            ws = wb[people_sheet_name]
            hdr_row, hmap = _find_header_row(ws, ("contact", "name", "person"))

            def col_for(*names: str) -> int | None:
                for n in names:
                    if n.lower() in hmap:
                        return hmap[n.lower()]
                return None

            c_id = col_for("id")
            c_name = col_for("contact", "name", "person")
            c_sal = col_for("dear…", "dear...", "salutation")
            c_circle = col_for("circle")
            c_email = col_for("email", "email to verify")
            c_email_ver = col_for("email verified")
            c_gmail = col_for("gmail", "email record")
            c_linkedin = col_for("linkedin", "profile")
            c_channels = col_for("channels")
            c_birthday = col_for("birthday")
            c_follow_date = col_for("follow up", "follow-up")
            c_occasions = col_for("occasions")
            c_history = col_for("history together", "history")
            c_private = col_for("private notes")
            c_followup = col_for(
                "follow-up plan (private)",
                "january conversation (private)",
                "followup plan",
                "follow-up plan",
            )
            c_addr_src = col_for("address source")
            c_geo = col_for("geography", "geography clue")
            c_affil = col_for("affiliation", "affiliation in source")
            c_pos = col_for("position", "position in export")
            c_evid = col_for("evidence")
            c_conn = col_for("connected")
            c_latest = col_for("latest sample")
            c_kit = col_for("keep in touch (days)", "keep in touch")
            c_last_contacted = col_for("last contacted (utc)", "last contacted")
            c_sent_on = col_for("sent on")
            c_placeholder = col_for("placeholder")
            c_sort = col_for("sort order")

            known_link_cols = {
                c for c in (c_addr_src, c_private, c_evid, c_gmail, c_linkedin) if c is not None
            }
            inv_header = {col_idx: hdr for hdr, col_idx in hmap.items()}

            for idx, r in enumerate(range(hdr_row + 1, ws.max_row + 1), start=1):
                name = _cell_str(ws.cell(r, c_name).value) if c_name else ""
                if not name:
                    continue

                def get_val(col_idx: int | None) -> str:
                    return _cell_str(ws.cell(r, col_idx).value) if col_idx else ""

                def get_lnk(col_idx: int | None) -> str:
                    return _cell_link(ws.cell(r, col_idx)) if col_idx else ""

                def get_text(col_idx: int | None) -> str:
                    raw = get_val(col_idx)
                    lnk = get_lnk(col_idx)
                    return "" if (lnk and raw == lnk) else raw

                raw_pid = get_val(c_id)
                if raw_pid:
                    scoped_pid = _scoped_import_id(session.workspace_id, "person", raw_pid)
                    existing = session.scalars(select(Person).where(Person.id == raw_pid)).first()
                    if existing is None:
                        existing = session.scalars(
                            select(Person).where(Person.id == scoped_pid)
                        ).first()
                    candidate_pids = [scoped_pid] if scope_new_ids else [raw_pid, scoped_pid]
                else:
                    default_pid = _default_row_id(session.workspace_id, "person", f"ROW{r:04d}")
                    scoped_pid = _scoped_import_id(session.workspace_id, "person", f"ROW{r:04d}")
                    existing = session.scalars(
                        select(Person).where(Person.id == default_pid)
                    ).first()
                    if existing is None and default_pid != scoped_pid:
                        existing = session.scalars(
                            select(Person).where(Person.id == scoped_pid)
                        ).first()
                    candidate_pids = (
                        [default_pid] if default_pid == scoped_pid else [default_pid, scoped_pid]
                    )

                if existing is not None:
                    if raw_pid:
                        person_id_map[raw_pid] = existing.id
                    if not overwrite_existing:
                        stats["people_skipped"] += 1
                        continue

                addr_src_url = get_lnk(c_addr_src)
                priv_url = get_lnk(c_private)
                evid_url = get_lnk(c_evid)
                gmail_url = get_lnk(c_gmail)
                if not gmail_url:
                    raw_gmail_val = get_val(c_gmail)
                    if raw_gmail_val.startswith(("http://", "https://")):
                        gmail_url = raw_gmail_val
                linkedin_url = get_lnk(c_linkedin)
                if not linkedin_url:
                    raw_li_val = get_val(c_linkedin)
                    if raw_li_val.startswith(("http://", "https://")):
                        linkedin_url = raw_li_val

                addr_src_text = get_text(c_addr_src)
                priv_text = get_text(c_private)
                evid_text = get_text(c_evid)

                extra_links: dict[str, str] = {}
                extra_comments: dict[str, str] = {}
                for c_idx in range(1, ws.max_column + 1):
                    cell = ws.cell(r, c_idx)
                    lnk = _cell_link(cell)
                    if lnk:
                        stats["links_preserved"] += 1
                        if c_idx not in known_link_cols:
                            extra_links[inv_header.get(c_idx, f"col_{c_idx}")] = lnk
                    cmt = _cell_comment(cell)
                    if cmt:
                        stats["comments_preserved"] += 1
                        extra_comments[inv_header.get(c_idx, f"col_{c_idx}")] = cmt

                salutation = get_text(c_sal)
                if not salutation and people_sheet_name == "Contacts":
                    salutation = name.split()[0]

                keep_in_touch_days = _parse_optional_int(get_val(c_kit)) if c_kit else None
                last_contacted = _parse_timestamp(get_val(c_last_contacted)) if c_last_contacted else None
                if last_contacted is None and c_sent_on:
                    last_contacted = _parse_timestamp(get_val(c_sent_on))
                is_placeholder = _parse_bool_flag(get_val(c_placeholder)) if c_placeholder else False
                parsed_sort = _parse_optional_int(get_val(c_sort)) if c_sort else None
                sort_order = parsed_sort if parsed_sort is not None else idx

                if existing is not None:
                    person = existing
                    person.name = name
                    person.salutation_name = salutation
                    person.circle = get_text(c_circle)
                    person.history = get_text(c_history)
                    person.private_notes = priv_text
                    person.private_notes_url = priv_url
                    person.followup_plan = get_text(c_followup)
                    person.geography = get_text(c_geo)
                    person.affiliation = get_text(c_affil)
                    person.position = get_text(c_pos)
                    person.address_source = addr_src_text
                    person.address_source_url = addr_src_url
                    person.evidence = evid_text
                    person.evidence_url = evid_url
                    person.connected_date = get_text(c_conn)
                    person.latest_sample = get_text(c_latest)
                    person.keep_in_touch_days = keep_in_touch_days
                    person.last_contacted_at = last_contacted
                    person.extra_links_json = json.dumps(extra_links, sort_keys=True, ensure_ascii=False)
                    person.extra_comments_json = json.dumps(
                        extra_comments, sort_keys=True, ensure_ascii=False
                    )
                    person.sort_order = sort_order
                    person.is_placeholder = is_placeholder
                    person.updated_at = now
                    session.execute(delete(PersonChannel).where(PersonChannel.person_id == person.id))
                    session.execute(delete(OccasionDate).where(OccasionDate.person_id == person.id))
                    stats["people_updated"] += 1
                else:
                    person_extra_links_json = json.dumps(
                        extra_links, sort_keys=True, ensure_ascii=False
                    )
                    person_extra_comments_json = json.dumps(
                        extra_comments, sort_keys=True, ensure_ascii=False
                    )
                    person_fields: dict[str, Any] = {
                        "workspace_id": session.workspace_id,
                        "name": name,
                        "salutation_name": salutation,
                        "circle": get_text(c_circle),
                        "history": get_text(c_history),
                        "private_notes": priv_text,
                        "private_notes_url": priv_url,
                        "followup_plan": get_text(c_followup),
                        "geography": get_text(c_geo),
                        "affiliation": get_text(c_affil),
                        "position": get_text(c_pos),
                        "address_source": addr_src_text,
                        "address_source_url": addr_src_url,
                        "evidence": evid_text,
                        "evidence_url": evid_url,
                        "connected_date": get_text(c_conn),
                        "latest_sample": get_text(c_latest),
                        "keep_in_touch_days": keep_in_touch_days,
                        "last_contacted_at": last_contacted,
                        "extra_links_json": person_extra_links_json,
                        "extra_comments_json": person_extra_comments_json,
                        "sort_order": sort_order,
                        "is_placeholder": is_placeholder,
                        "created_at": now,
                        "updated_at": now,
                    }
                    person = _insert_with_id_candidates(
                        session,
                        candidate_pids,
                        lambda cid: Person(id=cid, **person_fields),
                    )
                    if raw_pid:
                        person_id_map[raw_pid] = person.id
                    stats["people_imported"] += 1

                session.flush()

                # Import typed person_channels
                raw_channels = _parse_json_list(get_val(c_channels)) if c_channels else None
                if raw_channels is not None:
                    for ch in raw_channels:
                        ctype = str(ch.get("channel_type") or "").strip()
                        val = str(ch.get("value") or "").strip()
                        if not ctype or not val:
                            continue
                        session.add(
                            PersonChannel(
                                workspace_id=session.workspace_id,
                                person_id=person.id,
                                channel_type=ctype,
                                label=str(ch.get("label") or "").strip(),
                                value=val,
                                is_primary=bool(ch.get("is_primary", False)),
                                verified=bool(ch.get("verified", False)),
                                source=str(ch.get("source") or "").strip(),
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        stats["channels_imported"] += 1
                else:
                    email_val = get_val(c_email)
                    if email_val:
                        session.add(
                            PersonChannel(
                                workspace_id=session.workspace_id,
                                person_id=person.id,
                                channel_type="email",
                                label="primary",
                                value=email_val,
                                is_primary=True,
                                verified=_parse_bool_flag(get_val(c_email_ver)) if c_email_ver else False,
                                source=addr_src_text,
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        stats["channels_imported"] += 1
                    if gmail_url:
                        session.add(
                            PersonChannel(
                                workspace_id=session.workspace_id,
                                person_id=person.id,
                                channel_type="gmail",
                                label="gmail",
                                value=gmail_url,
                                is_primary=False,
                                verified=False,
                                source="xlsx",
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        stats["channels_imported"] += 1
                    if linkedin_url:
                        session.add(
                            PersonChannel(
                                workspace_id=session.workspace_id,
                                person_id=person.id,
                                channel_type="linkedin",
                                label="linkedin",
                                value=linkedin_url,
                                is_primary=False,
                                verified=False,
                                source="xlsx",
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        stats["channels_imported"] += 1

                # Import typed occasion_dates
                raw_occasions = _parse_json_list(get_val(c_occasions)) if c_occasions else None
                if raw_occasions is not None:
                    for occ in raw_occasions:
                        otype = str(occ.get("occasion_type") or "custom").strip()
                        if otype not in VALID_OCCASION_TYPES:
                            otype = "custom"
                        rec = str(occ.get("recurrence") or "annual").strip()
                        if rec not in VALID_RECURRENCES:
                            rec = "annual" if otype in ("birthday", "anniversary", "work_anniversary") else "none"
                        raw_date = str(occ.get("raw_date") or "").strip()
                        year = occ.get("year")
                        month = occ.get("month")
                        day = occ.get("day")
                        if year is None and month is None and day is None and raw_date:
                            year, month, day = _parse_date_parts(raw_date)
                        session.add(
                            OccasionDate(
                                workspace_id=session.workspace_id,
                                person_id=person.id,
                                occasion_type=otype,
                                label=str(occ.get("label") or "").strip(),
                                raw_date=raw_date,
                                month=int(month) if month is not None else None,
                                day=int(day) if day is not None else None,
                                year=int(year) if year is not None else None,
                                recurrence=rec,
                                notes=str(occ.get("notes") or ""),
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        stats["occasions_imported"] += 1
                else:
                    bday_raw = get_val(c_birthday)
                    if bday_raw:
                        by, bm, bd = _parse_date_parts(bday_raw)
                        session.add(
                            OccasionDate(
                                workspace_id=session.workspace_id,
                                person_id=person.id,
                                occasion_type="birthday",
                                label="Birthday",
                                raw_date=bday_raw,
                                month=bm,
                                day=bd,
                                year=by,
                                recurrence="annual",
                                notes="",
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        stats["occasions_imported"] += 1
                    fup_raw = get_val(c_follow_date)
                    if fup_raw:
                        fy, fm, fd = _parse_date_parts(fup_raw)
                        session.add(
                            OccasionDate(
                                workspace_id=session.workspace_id,
                                person_id=person.id,
                                occasion_type="follow_up",
                                label="Follow-up",
                                raw_date=fup_raw,
                                month=fm,
                                day=fd,
                                year=fy,
                                recurrence="none",
                                notes="",
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        stats["occasions_imported"] += 1

            session.flush()

        if "Directory" in wb.sheetnames:
            ws_dir = wb["Directory"]
            hdr_row, hmap = _find_header_row(ws_dir, ("contact", "name"))

            def dcol(*names: str) -> int | None:
                for n in names:
                    if n.lower() in hmap:
                        return hmap[n.lower()]
                return None

            c_name = dcol("contact", "name")
            c_status = dcol("status at import")
            c_org = dcol("organization")
            c_role = dcol("role at export")
            c_conn = dcol("connected")
            c_msgs = dcol("messages out / in", "messages (out/in)")
            c_end = dcol("endorsed you / by you", "endorsements")
            c_prof = dcol("profile", "linkedin")
            c_id = dcol("id")
            c_email = dcol("export email to check", "export email")
            c_promoted = dcol("promoted person id", "promoted contact id")

            known_dir_link_cols = {c_prof} if c_prof is not None else set()
            inv_dir_header = {col_idx: hdr for hdr, col_idx in hmap.items()}
            existing_person_ids = set(session.scalars(select(Person.id)).all())

            for r in range(hdr_row + 1, ws_dir.max_row + 1):
                name = _cell_str(ws_dir.cell(r, c_name).value) if c_name else ""
                if not name:
                    continue

                def dval(col_idx: int | None) -> str:
                    return _cell_str(ws_dir.cell(r, col_idx).value) if col_idx else ""

                def dtext(col_idx: int | None) -> str:
                    raw = dval(col_idx)
                    lnk = _cell_link(ws_dir.cell(r, col_idx)) if col_idx else ""
                    return "" if (lnk and raw == lnk) else raw

                raw_did = dval(c_id)
                if raw_did:
                    scoped_did = _scoped_import_id(session.workspace_id, "dir", raw_did)
                    existing_dir = session.scalars(
                        select(DirectoryEntry).where(DirectoryEntry.id == raw_did)
                    ).first()
                    if existing_dir is None:
                        existing_dir = session.scalars(
                            select(DirectoryEntry).where(DirectoryEntry.id == scoped_did)
                        ).first()
                    candidate_dids = [scoped_did] if scope_new_ids else [raw_did, scoped_did]
                else:
                    default_did = _default_row_id(session.workspace_id, "dir", f"DIR{r:05d}")
                    scoped_did = _scoped_import_id(session.workspace_id, "dir", f"DIR{r:05d}")
                    existing_dir = session.scalars(
                        select(DirectoryEntry).where(DirectoryEntry.id == default_did)
                    ).first()
                    if existing_dir is None and default_did != scoped_did:
                        existing_dir = session.scalars(
                            select(DirectoryEntry).where(DirectoryEntry.id == scoped_did)
                        ).first()
                    candidate_dids = (
                        [default_did] if default_did == scoped_did else [default_did, scoped_did]
                    )
                if existing_dir is not None and not overwrite_existing:
                    stats["directory_skipped"] += 1
                    continue

                linkedin_url = _cell_link(ws_dir.cell(r, c_prof)) if c_prof else ""
                if not linkedin_url and c_prof:
                    raw_prof = dval(c_prof)
                    if raw_prof.startswith(("http://", "https://")):
                        linkedin_url = raw_prof

                extra_links: dict[str, str] = {}
                extra_comments: dict[str, str] = {}
                for c_idx in range(1, ws_dir.max_column + 1):
                    cell = ws_dir.cell(r, c_idx)
                    lnk = _cell_link(cell)
                    if lnk:
                        stats["links_preserved"] += 1
                        if c_idx not in known_dir_link_cols:
                            extra_links[inv_dir_header.get(c_idx, f"col_{c_idx}")] = lnk
                    cmt = _cell_comment(cell)
                    if cmt:
                        stats["comments_preserved"] += 1
                        extra_comments[inv_dir_header.get(c_idx, f"col_{c_idx}")] = cmt

                raw_promoted = dval(c_promoted)
                mapped_promoted = person_id_map.get(raw_promoted) if raw_promoted else None
                if mapped_promoted is None and raw_promoted:
                    if raw_promoted in existing_person_ids:
                        mapped_promoted = raw_promoted
                    else:
                        candidate_scoped_pid = _scoped_import_id(
                            session.workspace_id, "person", raw_promoted
                        )
                        if candidate_scoped_pid in existing_person_ids:
                            mapped_promoted = candidate_scoped_pid
                promoted_pid = mapped_promoted if mapped_promoted in existing_person_ids else None

                if existing_dir is not None:
                    existing_dir.name = name
                    existing_dir.status_at_import = dtext(c_status)
                    existing_dir.organization = dtext(c_org)
                    existing_dir.role_at_export = dtext(c_role)
                    existing_dir.connected_date = dtext(c_conn)
                    existing_dir.messages_out_in = dtext(c_msgs)
                    existing_dir.endorsements = dtext(c_end)
                    existing_dir.linkedin_url = linkedin_url
                    existing_dir.export_email = dtext(c_email)
                    existing_dir.promoted_person_id = promoted_pid
                    existing_dir.extra_links_json = json.dumps(
                        extra_links, sort_keys=True, ensure_ascii=False
                    )
                    existing_dir.extra_comments_json = json.dumps(
                        extra_comments, sort_keys=True, ensure_ascii=False
                    )
                    existing_dir.updated_at = now
                    stats["directory_updated"] += 1
                else:
                    dir_fields: dict[str, Any] = {
                        "workspace_id": session.workspace_id,
                        "name": name,
                        "status_at_import": dtext(c_status),
                        "organization": dtext(c_org),
                        "role_at_export": dtext(c_role),
                        "connected_date": dtext(c_conn),
                        "messages_out_in": dtext(c_msgs),
                        "endorsements": dtext(c_end),
                        "linkedin_url": linkedin_url,
                        "export_email": dtext(c_email),
                        "promoted_person_id": promoted_pid,
                        "extra_links_json": json.dumps(
                            extra_links, sort_keys=True, ensure_ascii=False
                        ),
                        "extra_comments_json": json.dumps(
                            extra_comments, sort_keys=True, ensure_ascii=False
                        ),
                        "created_at": now,
                        "updated_at": now,
                    }
                    _insert_with_id_candidates(
                        session,
                        candidate_dids,
                        lambda cid: DirectoryEntry(id=cid, **dir_fields),
                    )
                    stats["directory_imported"] += 1

            session.flush()

        if commit:
            session.commit()
    finally:
        wb.close()

    return stats


def export_workspace_workbook(
    session: WorkspaceScopedSession,
    out_path: Path | str,
) -> Path:
    """Export ``People``, ``Directory``, and ``Sent History`` from a v1.0.0 workspace with links and comments."""
    openpyxl = _require_openpyxl()
    from openpyxl.comments import Comment  # type: ignore
    from openpyxl.styles import Font, PatternFill  # type: ignore

    wb = openpyxl.Workbook()
    header_fill = PatternFill(start_color="233B50", end_color="233B50", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    # Load workspace data deterministically
    people = list(
        session.scalars(
            select(Person).order_by(Person.sort_order.asc(), Person.id.asc())
        ).all()
    )
    all_channels = list(
        session.scalars(
            select(PersonChannel).order_by(
                PersonChannel.person_id.asc(),
                PersonChannel.is_primary.desc(),
                PersonChannel.channel_type.asc(),
                PersonChannel.label.asc(),
                PersonChannel.value.asc(),
                PersonChannel.id.asc(),
            )
        ).all()
    )
    all_occasions = list(
        session.scalars(
            select(OccasionDate).order_by(
                OccasionDate.person_id.asc(),
                OccasionDate.occasion_type.asc(),
                OccasionDate.month.asc(),
                OccasionDate.day.asc(),
                OccasionDate.year.asc(),
                OccasionDate.raw_date.asc(),
                OccasionDate.id.asc(),
            )
        ).all()
    )
    directory_rows = list(
        session.scalars(select(DirectoryEntry).order_by(DirectoryEntry.id.asc())).all()
    )
    sent_rows = list(
        session.scalars(
            select(SentMessage).order_by(SentMessage.sent_at.desc(), SentMessage.id.desc())
        ).all()
    )

    channels_by_person: dict[str, list[PersonChannel]] = {}
    for ch in all_channels:
        channels_by_person.setdefault(ch.person_id, []).append(ch)

    occasions_by_person: dict[str, list[OccasionDate]] = {}
    for occ in all_occasions:
        occasions_by_person.setdefault(occ.person_id, []).append(occ)

    # --- Sheet 1: People ---
    ws_people = wb.active
    ws_people.title = "People"

    base_people_lower = {h.lower(): idx for idx, h in enumerate(_PEOPLE_BASE_HEADERS, start=1)}
    extra_people_cols_set: set[str] = set()
    parsed_people_extras: dict[str, tuple[dict[str, str], dict[str, str]]] = {}

    for p in people:
        elinks = _parse_json_dict(p.extra_links_json)
        ecomms = _parse_json_dict(p.extra_comments_json)
        parsed_people_extras[p.id] = (elinks, ecomms)
        for k in elinks:
            kl = k.lower()
            if kl not in base_people_lower:
                extra_people_cols_set.add(kl)
        for k in ecomms:
            kl = k.lower()
            if kl not in base_people_lower:
                extra_people_cols_set.add(kl)

    extra_people_headers = sorted(extra_people_cols_set)
    people_headers = list(_PEOPLE_BASE_HEADERS) + extra_people_headers
    people_col_map = {h.lower(): idx for idx, h in enumerate(people_headers, start=1)}

    ws_people.append(people_headers)
    for c in range(1, len(people_headers) + 1):
        cell = ws_people.cell(1, c)
        cell.fill = header_fill
        cell.font = header_font
    ws_people.freeze_panes = "C2"

    for row_idx, p in enumerate(people, start=2):
        p_channels = channels_by_person.get(p.id, [])
        p_occasions = occasions_by_person.get(p.id, [])

        email_channels = [ch for ch in p_channels if ch.channel_type == "email"]
        primary_email = next((ch for ch in email_channels if ch.is_primary), None) or (
            email_channels[0] if email_channels else None
        )
        gmail_ch = next((ch for ch in p_channels if ch.channel_type == "gmail"), None)
        linkedin_ch = next((ch for ch in p_channels if ch.channel_type == "linkedin"), None)

        bday_occ = next((o for o in p_occasions if o.occasion_type == "birthday"), None)
        fup_occ = next((o for o in p_occasions if o.occasion_type == "follow_up"), None)

        channels_json = (
            json.dumps(
                [
                    {
                        "channel_type": ch.channel_type,
                        "label": ch.label,
                        "value": ch.value,
                        "is_primary": bool(ch.is_primary),
                        "verified": bool(ch.verified),
                        "source": ch.source,
                    }
                    for ch in p_channels
                ],
                ensure_ascii=False,
            )
            if p_channels
            else ""
        )
        occasions_json = (
            json.dumps(
                [
                    {
                        "occasion_type": o.occasion_type,
                        "label": o.label,
                        "raw_date": o.raw_date,
                        "month": o.month,
                        "day": o.day,
                        "year": o.year,
                        "recurrence": o.recurrence,
                        "notes": o.notes,
                    }
                    for o in p_occasions
                ],
                ensure_ascii=False,
            )
            if p_occasions
            else ""
        )

        row_values: list[Any] = [
            p.id,
            p.name,
            p.salutation_name,
            p.circle,
            primary_email.value if primary_email else "",
            "Yes" if (primary_email and primary_email.verified) else "",
            "Gmail" if gmail_ch else "",
            "LinkedIn" if linkedin_ch else "",
            channels_json,
            bday_occ.raw_date if bday_occ else "",
            fup_occ.raw_date if fup_occ else "",
            occasions_json,
            p.history,
            p.private_notes,
            p.followup_plan,
            p.address_source,
            p.geography,
            p.affiliation,
            p.position,
            p.evidence,
            p.connected_date,
            p.latest_sample,
            p.keep_in_touch_days if p.keep_in_touch_days is not None else "",
            p.last_contacted_at.isoformat() if p.last_contacted_at is not None else "",
            "Yes" if p.is_placeholder else "",
            p.sort_order,
        ] + ["" for _ in extra_people_headers]
        ws_people.append(row_values)

        if gmail_ch and gmail_ch.value:
            _set_cell_hyperlink(ws_people.cell(row_idx, people_col_map["gmail"]), gmail_ch.value)
        if linkedin_ch and linkedin_ch.value:
            _set_cell_hyperlink(
                ws_people.cell(row_idx, people_col_map["linkedin"]), linkedin_ch.value
            )
        if p.private_notes_url:
            _set_cell_hyperlink(
                ws_people.cell(row_idx, people_col_map["private notes"]), p.private_notes_url
            )
        if p.address_source_url:
            _set_cell_hyperlink(
                ws_people.cell(row_idx, people_col_map["address source"]), p.address_source_url
            )
        if p.evidence_url:
            _set_cell_hyperlink(
                ws_people.cell(row_idx, people_col_map["evidence"]), p.evidence_url
            )

        elinks, ecomms = parsed_people_extras[p.id]
        for k, url in elinks.items():
            col_idx = people_col_map.get(k.lower())
            if col_idx is not None:
                _set_cell_hyperlink(ws_people.cell(row_idx, col_idx), url)
        for k, cmt_text in ecomms.items():
            col_idx = people_col_map.get(k.lower())
            if col_idx is not None:
                _set_cell_comment(ws_people.cell(row_idx, col_idx), cmt_text, Comment)

    # --- Sheet 2: Directory ---
    ws_dir = wb.create_sheet("Directory")
    base_dir_lower = {h.lower(): idx for idx, h in enumerate(_DIRECTORY_BASE_HEADERS, start=1)}
    extra_dir_cols_set: set[str] = set()
    parsed_dir_extras: dict[str, tuple[dict[str, str], dict[str, str]]] = {}

    for d in directory_rows:
        elinks = _parse_json_dict(d.extra_links_json)
        ecomms = _parse_json_dict(d.extra_comments_json)
        parsed_dir_extras[d.id] = (elinks, ecomms)
        for k in elinks:
            kl = k.lower()
            if kl not in base_dir_lower:
                extra_dir_cols_set.add(kl)
        for k in ecomms:
            kl = k.lower()
            if kl not in base_dir_lower:
                extra_dir_cols_set.add(kl)

    extra_dir_headers = sorted(extra_dir_cols_set)
    dir_headers = list(_DIRECTORY_BASE_HEADERS) + extra_dir_headers
    dir_col_map = {h.lower(): idx for idx, h in enumerate(dir_headers, start=1)}

    ws_dir.append(dir_headers)
    for c in range(1, len(dir_headers) + 1):
        cell = ws_dir.cell(1, c)
        cell.fill = header_fill
        cell.font = header_font
    ws_dir.freeze_panes = "C2"

    for row_idx, d in enumerate(directory_rows, start=2):
        row_values = [
            d.id,
            d.name,
            d.status_at_import,
            d.organization,
            d.role_at_export,
            d.connected_date,
            d.messages_out_in,
            d.endorsements,
            "LinkedIn" if d.linkedin_url else "",
            d.export_email,
            d.promoted_person_id or "",
        ] + ["" for _ in extra_dir_headers]
        ws_dir.append(row_values)

        if d.linkedin_url:
            _set_cell_hyperlink(ws_dir.cell(row_idx, dir_col_map["profile"]), d.linkedin_url)

        elinks, ecomms = parsed_dir_extras[d.id]
        for k, url in elinks.items():
            col_idx = dir_col_map.get(k.lower())
            if col_idx is not None:
                _set_cell_hyperlink(ws_dir.cell(row_idx, col_idx), url)
        for k, cmt_text in ecomms.items():
            col_idx = dir_col_map.get(k.lower())
            if col_idx is not None:
                _set_cell_comment(ws_dir.cell(row_idx, col_idx), cmt_text, Comment)

    # --- Sheet 3: Sent History ---
    ws_sent = wb.create_sheet("Sent History")
    sent_headers = [
        "Sent At (UTC)",
        "Person ID",
        "Household ID",
        "Mode",
        "From",
        "To",
        "Bcc",
        "Subject",
        "Template",
        "Status",
        "EML Blob Key",
        "Archive Warning",
        "Error",
    ]
    ws_sent.append(sent_headers)
    for c in range(1, len(sent_headers) + 1):
        cell = ws_sent.cell(1, c)
        cell.fill = header_fill
        cell.font = header_font
    ws_sent.freeze_panes = "A2"

    for item in sent_rows:
        mode = "TEST" if item.is_test else ("SCHED" if item.scheduled_job_id else "LIVE")
        try:
            bcc_list = json.loads(item.bcc_json or "[]")
            if not isinstance(bcc_list, list):
                bcc_list = []
        except json.JSONDecodeError:
            bcc_list = []
        ws_sent.append(
            [
                item.sent_at.isoformat() if item.sent_at is not None else "",
                item.person_id or "",
                item.household_id or "",
                mode,
                item.from_email,
                item.to_addr,
                ", ".join(str(x) for x in bcc_list),
                item.subject,
                item.template,
                item.status,
                item.eml_blob_key,
                item.archive_warning,
                item.error,
            ]
        )

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(target))
    wb.close()
    return target


# ---------------------------------------------------------------------------
# Prototype compatibility + unified dispatch
# ---------------------------------------------------------------------------


def _import_prototype_workbook(
    xlsx_path: Path,
    db_path: Path,
    *,
    overwrite_existing: bool = False,
) -> dict[str, int]:
    openpyxl = _require_openpyxl()
    wb = openpyxl.load_workbook(str(xlsx_path), read_only=False, data_only=True)
    db_mod.init_db(db_path)

    stats = {
        "contacts_imported": 0,
        "contacts_updated": 0,
        "contacts_skipped": 0,
        "directory_imported": 0,
        "links_preserved": 0,
        "comments_preserved": 0,
    }
    now = db_mod.now_utc_iso()

    with db_mod.connect(db_path) as conn:
        sheet_name = "Contacts" if "Contacts" in wb.sheetnames else ("People" if "People" in wb.sheetnames else None)
        if sheet_name is not None:
            ws = wb[sheet_name]
            hdr_row, hmap = _find_header_row(ws, ("contact", "name"))

            def col_for(*names: str) -> int | None:
                for n in names:
                    if n.lower() in hmap:
                        return hmap[n.lower()]
                return None

            c_name = col_for("contact", "name")
            c_wave = col_for("wave")
            c_circle = col_for("circle")
            c_history = col_for("history together", "history")
            c_idea = col_for("holiday note idea", "note idea")
            c_email = col_for("email to verify", "email")
            c_addr_src = col_for("address source")
            c_sal = col_for("dear…", "dear...", "salutation")
            c_decision = col_for("decision")
            c_approved = col_for("approved detail for card", "approved detail")
            c_private = col_for("private notes")
            c_followup = col_for(
                "january conversation (private)",
                "follow-up plan (private)",
                "followup plan",
                "follow-up plan",
            )
            c_geo = col_for("geography clue", "geography")
            c_affil = col_for("affiliation in source", "affiliation")
            c_pos = col_for("position in export", "position")
            c_evid = col_for("evidence")
            c_conn = col_for("connected")
            c_latest = col_for("latest sample")
            c_email_rec = col_for("email record", "gmail")
            c_profile = col_for("profile", "linkedin")
            c_id = col_for("id")
            c_sent_on = col_for("sent on")
            c_follow_date = col_for("follow up", "follow-up")
            c_birthday = col_for("birthday")

            known_link_cols = {c_addr_src, c_private, c_evid, c_email_rec, c_profile}
            known_comment_cols = {c_idea}
            inv_header = {col_idx: hdr for hdr, col_idx in hmap.items()}

            for idx, r in enumerate(range(hdr_row + 1, ws.max_row + 1), start=1):
                name = _cell_str(ws.cell(r, c_name).value) if c_name else ""
                if not name:
                    continue

                def get_val(col_idx: int | None) -> str:
                    return _cell_str(ws.cell(r, col_idx).value) if col_idx else ""

                def get_lnk(col_idx: int | None) -> str:
                    return _cell_link(ws.cell(r, col_idx)) if col_idx else ""

                def get_text(col_idx: int | None) -> str:
                    raw = get_val(col_idx)
                    lnk = get_lnk(col_idx)
                    return "" if (lnk and raw == lnk) else raw

                def get_cmt(col_idx: int | None) -> str:
                    return _cell_comment(ws.cell(r, col_idx)) if col_idx else ""

                cid = get_val(c_id) or f"ROW{r:04d}"
                addr_src_url = get_lnk(c_addr_src)
                priv_url = get_lnk(c_private)
                evid_url = get_lnk(c_evid)
                gmail_url = get_lnk(c_email_rec)
                linkedin_url = get_lnk(c_profile)
                idea_comment = get_cmt(c_idea)

                extra_links: dict[str, str] = {}
                extra_comments: dict[str, str] = {}
                for c_idx in range(1, ws.max_column + 1):
                    cell = ws.cell(r, c_idx)
                    lnk = _cell_link(cell)
                    if lnk:
                        stats["links_preserved"] += 1
                        if c_idx not in known_link_cols:
                            extra_links[inv_header.get(c_idx, f"col_{c_idx}")] = lnk
                    cmt = _cell_comment(cell)
                    if cmt:
                        stats["comments_preserved"] += 1
                        if c_idx not in known_comment_cols:
                            extra_comments[inv_header.get(c_idx, f"col_{c_idx}")] = cmt

                raw_decision = get_val(c_decision) or "Review"
                if raw_decision not in db_mod.VALID_DECISIONS:
                    raw_decision = "Review"

                existing = conn.execute("SELECT id FROM contacts WHERE id = ?", (cid,)).fetchone()
                if existing and not overwrite_existing:
                    stats["contacts_skipped"] += 1
                    continue

                row_values = (
                    cid,
                    name,
                    get_val(c_wave),
                    get_val(c_circle),
                    get_val(c_history),
                    get_val(c_idea),
                    idea_comment,
                    get_val(c_email),
                    0,
                    get_val(c_addr_src),
                    addr_src_url,
                    get_val(c_sal) or name.split()[0],
                    raw_decision,
                    get_val(c_approved),
                    get_val(c_private),
                    priv_url,
                    get_val(c_followup),
                    get_val(c_geo),
                    get_val(c_affil),
                    get_val(c_pos),
                    get_val(c_evid),
                    evid_url,
                    get_val(c_conn),
                    get_val(c_latest),
                    gmail_url,
                    linkedin_url,
                    get_val(c_birthday),
                    get_val(c_sent_on),
                    get_val(c_follow_date),
                    json.dumps(extra_links, ensure_ascii=False),
                    json.dumps(extra_comments, ensure_ascii=False),
                    idx,
                    now,
                    now,
                )
                if existing:
                    conn.execute(
                        """
                        UPDATE contacts SET
                            name=?, wave=?, circle=?, history=?, note_idea=?, note_idea_comment=?,
                            email=?, email_verified=?, address_source=?, address_source_url=?,
                            salutation_name=?, decision=?, approved_detail=?, private_notes=?,
                            private_notes_url=?, followup_plan=?, geography=?, affiliation=?, position=?,
                            evidence=?, evidence_url=?, connected_date=?, latest_sample=?,
                            gmail_url=?, linkedin_url=?, birthday=?, sent_on=?, follow_up_date=?,
                            extra_links_json=?, extra_comments_json=?, sort_order=?, updated_at=?
                        WHERE id=?
                        """,
                        row_values[1:32] + (now, cid),
                    )
                    stats["contacts_updated"] += 1
                else:
                    conn.execute(
                        """
                        INSERT INTO contacts (
                            id, name, wave, circle, history, note_idea, note_idea_comment,
                            email, email_verified, address_source, address_source_url,
                            salutation_name, decision, approved_detail, private_notes,
                            private_notes_url, followup_plan, geography, affiliation, position,
                            evidence, evidence_url, connected_date, latest_sample,
                            gmail_url, linkedin_url, birthday, sent_on, follow_up_date,
                            extra_links_json, extra_comments_json, sort_order, created_at, updated_at
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        """,
                        row_values,
                    )
                    stats["contacts_imported"] += 1

        if "Directory" in wb.sheetnames:
            ws = wb["Directory"]
            hdr_row, hmap = _find_header_row(ws, ("contact", "name"))

            def dcol(*names: str) -> int | None:
                for n in names:
                    if n.lower() in hmap:
                        return hmap[n.lower()]
                return None

            c_name = dcol("contact", "name")
            c_status = dcol("status at import")
            c_org = dcol("organization")
            c_role = dcol("role at export")
            c_conn = dcol("connected")
            c_msgs = dcol("messages out / in", "messages (out/in)")
            c_end = dcol("endorsed you / by you", "endorsements")
            c_prof = dcol("profile", "linkedin")
            c_id = dcol("id")
            c_email = dcol("export email to check", "export email")

            for r in range(hdr_row + 1, ws.max_row + 1):
                name = _cell_str(ws.cell(r, c_name).value) if c_name else ""
                if not name:
                    continue

                def dval(col_idx: int | None) -> str:
                    return _cell_str(ws.cell(r, col_idx).value) if col_idx else ""

                did = dval(c_id) or f"DIR{r:05d}"
                linkedin_url = _cell_link(ws.cell(r, c_prof)) if c_prof else ""
                conn.execute(
                    """
                    INSERT INTO directory (
                        id, name, status_at_import, organization, role_at_export,
                        connected_date, messages_out_in, endorsements, linkedin_url,
                        export_email, promoted_contact_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name = excluded.name,
                        status_at_import = excluded.status_at_import,
                        organization = excluded.organization,
                        role_at_export = excluded.role_at_export,
                        connected_date = excluded.connected_date,
                        messages_out_in = excluded.messages_out_in,
                        endorsements = excluded.endorsements,
                        linkedin_url = excluded.linkedin_url,
                        export_email = excluded.export_email,
                        updated_at = excluded.updated_at
                    """,
                    (
                        did,
                        name,
                        dval(c_status),
                        dval(c_org),
                        dval(c_role),
                        dval(c_conn),
                        dval(c_msgs),
                        dval(c_end),
                        linkedin_url,
                        dval(c_email),
                        now,
                    ),
                )
                stats["directory_imported"] += 1

    wb.close()
    return stats


def _export_prototype_workbook(db_path: Path, out_path: Path) -> Path:
    openpyxl = _require_openpyxl()
    from openpyxl.styles import Font, PatternFill  # type: ignore

    wb = openpyxl.Workbook()
    header_fill = PatternFill(start_color="233B50", end_color="233B50", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    # Sheet 1: Contacts
    ws = wb.active
    ws.title = "Contacts"
    headers = [
        "ID", "Contact", "Wave", "Circle", "Decision", "Email", "Email Verified",
        "Dear…", "Approved detail for card", "Sent on", "Follow up", "Birthday",
        "History together", "Note idea", "Note idea comment", "Private notes",
        "Follow-up plan (private)", "Address source", "Geography", "Affiliation",
        "Position", "Evidence", "Connected", "Latest sample", "Gmail", "LinkedIn",
    ]
    ws.append(headers)
    for c in range(1, len(headers) + 1):
        cell = ws.cell(1, c)
        cell.fill = header_fill
        cell.font = header_font
    ws.freeze_panes = "C2"

    for row_idx, item in enumerate(db_mod.list_contacts(db_path), start=2):
        ws.append([
            item["id"],
            item["name"],
            item["wave"],
            item["circle"],
            item["decision"],
            item["email"],
            "Yes" if item["email_verified"] else "",
            item["salutation_name"],
            item["approved_detail"],
            item["sent_on"],
            item["follow_up_date"],
            item["birthday"],
            item["history"],
            item["note_idea"],
            item["note_idea_comment"],
            item["private_notes"],
            item["followup_plan"],
            item["address_source"],
            item["geography"],
            item["affiliation"],
            item["position"],
            item["evidence"],
            item["connected_date"],
            item["latest_sample"],
            "Gmail" if item["gmail_url"] else "",
            "LinkedIn" if item["linkedin_url"] else "",
        ])
        if item["gmail_url"]:
            c_g = ws.cell(row_idx, 25)
            c_g.hyperlink = item["gmail_url"]
        if item["linkedin_url"]:
            c_l = ws.cell(row_idx, 26)
            c_l.hyperlink = item["linkedin_url"]

    # Sheet 2: Sent History
    ws_sent = wb.create_sheet("Sent History")
    sent_headers = [
        "Sent At (UTC)", "Contact ID", "Mode", "From", "To", "Bcc", "Subject",
        "Template", "Status", "EML File", "Error",
    ]
    ws_sent.append(sent_headers)
    for c in range(1, len(sent_headers) + 1):
        cell = ws_sent.cell(1, c)
        cell.fill = header_fill
        cell.font = header_font
    ws_sent.freeze_panes = "A2"
    for item in db_mod.list_sent_messages(db_path, limit=500):
        mode = "TEST" if item["is_test"] else ("SCHED" if item.get("scheduled_id") else "LIVE")
        ws_sent.append([
            item["timestamp"],
            item.get("contact_id", ""),
            mode,
            item["from"],
            item["to"],
            ", ".join(item.get("bcc") or []),
            item["subject"],
            item["template"],
            item["status"],
            item["eml_file"],
            item.get("error", ""),
        ])

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(out_path))
    return out_path


@overload
def import_workbook(
    xlsx_path: Path | str,
    target: WorkspaceScopedSession,
    *,
    overwrite_existing: bool = False,
) -> dict[str, int]: ...


@overload
def import_workbook(
    xlsx_path: Path | str,
    target: Path,
    *,
    overwrite_existing: bool = False,
) -> dict[str, int]: ...


def import_workbook(
    xlsx_path: Path | str,
    target: Path | WorkspaceScopedSession,
    *,
    overwrite_existing: bool = False,
) -> dict[str, int]:
    """Import an ``.xlsx`` workbook into either a v1.0.0 ``WorkspaceScopedSession`` or prototype SQLite path."""
    if isinstance(target, WorkspaceScopedSession):
        return import_workspace_workbook(
            xlsx_path,
            target,
            overwrite_existing=overwrite_existing,
        )
    return _import_prototype_workbook(
        Path(xlsx_path),
        Path(target),
        overwrite_existing=overwrite_existing,
    )


@overload
def export_workbook(source: WorkspaceScopedSession, out_path: Path | str) -> Path: ...


@overload
def export_workbook(source: Path, out_path: Path | str) -> Path: ...


def export_workbook(source: Path | WorkspaceScopedSession, out_path: Path | str) -> Path:
    """Export either a v1.0.0 ``WorkspaceScopedSession`` or prototype SQLite database to ``.xlsx``."""
    if isinstance(source, WorkspaceScopedSession):
        return export_workspace_workbook(source, out_path)
    return _export_prototype_workbook(Path(source), Path(out_path))
