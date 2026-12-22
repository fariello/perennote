"""SQLite storage layer for Perennote contacts, directory, drafts, schedules, and sent history."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

VALID_DECISIONS = ("Review", "Draft", "Scheduled", "Sent", "Hold", "Skip")
VALID_WAVES = ("A", "B", "C", "Joint", "Hold", "")

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS contacts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    wave TEXT NOT NULL DEFAULT '',
    circle TEXT NOT NULL DEFAULT '',
    history TEXT NOT NULL DEFAULT '',
    note_idea TEXT NOT NULL DEFAULT '',
    note_idea_comment TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    email_verified INTEGER NOT NULL DEFAULT 0,
    address_source TEXT NOT NULL DEFAULT '',
    address_source_url TEXT NOT NULL DEFAULT '',
    salutation_name TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT 'Review',
    approved_detail TEXT NOT NULL DEFAULT '',
    private_notes TEXT NOT NULL DEFAULT '',
    private_notes_url TEXT NOT NULL DEFAULT '',
    followup_plan TEXT NOT NULL DEFAULT '',
    geography TEXT NOT NULL DEFAULT '',
    affiliation TEXT NOT NULL DEFAULT '',
    position TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    evidence_url TEXT NOT NULL DEFAULT '',
    connected_date TEXT NOT NULL DEFAULT '',
    latest_sample TEXT NOT NULL DEFAULT '',
    gmail_url TEXT NOT NULL DEFAULT '',
    linkedin_url TEXT NOT NULL DEFAULT '',
    birthday TEXT NOT NULL DEFAULT '',
    sent_on TEXT NOT NULL DEFAULT '',
    follow_up_date TEXT NOT NULL DEFAULT '',
    extra_links_json TEXT NOT NULL DEFAULT '{}',
    extra_comments_json TEXT NOT NULL DEFAULT '{}',
    sort_order INTEGER NOT NULL DEFAULT 100000,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_contacts_wave_decision ON contacts(wave, decision, sort_order);
CREATE INDEX IF NOT EXISTS idx_contacts_circle ON contacts(circle);
CREATE INDEX IF NOT EXISTS idx_contacts_name ON contacts(name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS directory (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    status_at_import TEXT NOT NULL DEFAULT '',
    organization TEXT NOT NULL DEFAULT '',
    role_at_export TEXT NOT NULL DEFAULT '',
    connected_date TEXT NOT NULL DEFAULT '',
    messages_out_in TEXT NOT NULL DEFAULT '',
    endorsements TEXT NOT NULL DEFAULT '',
    linkedin_url TEXT NOT NULL DEFAULT '',
    export_email TEXT NOT NULL DEFAULT '',
    promoted_contact_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_directory_name ON directory(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_directory_org ON directory(organization COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS drafts (
    slug TEXT PRIMARY KEY,
    contact_id TEXT NOT NULL DEFAULT '',
    template TEXT NOT NULL DEFAULT 'holiday-classic',
    to_addr TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    subtitle TEXT NOT NULL DEFAULT '',
    salutation TEXT NOT NULL DEFAULT '',
    paragraphs_json TEXT NOT NULL DEFAULT '[]',
    closing TEXT NOT NULL DEFAULT 'Warmly,',
    include_signature_image INTEGER NOT NULL DEFAULT 1,
    footer_style TEXT NOT NULL DEFAULT 'personal',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_jobs (
    id TEXT PRIMARY KEY,
    contact_id TEXT NOT NULL DEFAULT '',
    slug TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'scheduled',
    send_at TEXT NOT NULL,
    sending_started_at TEXT NOT NULL DEFAULT '',
    sent_at TEXT NOT NULL DEFAULT '',
    cancelled_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    template TEXT NOT NULL DEFAULT '',
    from_email TEXT NOT NULL DEFAULT '',
    from_name TEXT NOT NULL DEFAULT '',
    to_addr TEXT NOT NULL DEFAULT '',
    bcc_json TEXT NOT NULL DEFAULT '[]',
    subject TEXT NOT NULL DEFAULT '',
    is_test INTEGER NOT NULL DEFAULT 0,
    eml_file TEXT NOT NULL DEFAULT '',
    sent_eml_file TEXT NOT NULL DEFAULT '',
    note_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_scheduled_status_time ON scheduled_jobs(status, send_at);
CREATE INDEX IF NOT EXISTS idx_scheduled_contact ON scheduled_jobs(contact_id);

CREATE TABLE IF NOT EXISTS sent_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id TEXT NOT NULL DEFAULT '',
    slug TEXT NOT NULL DEFAULT '',
    scheduled_id TEXT NOT NULL DEFAULT '',
    template TEXT NOT NULL DEFAULT '',
    from_email TEXT NOT NULL DEFAULT '',
    to_addr TEXT NOT NULL DEFAULT '',
    bcc_json TEXT NOT NULL DEFAULT '[]',
    subject TEXT NOT NULL DEFAULT '',
    is_test INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'sent',
    eml_file TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    sent_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sent_contact ON sent_messages(contact_id, sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_sent_time ON sent_messages(sent_at DESC);
"""


def now_utc_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not db_path.exists()
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()
    if is_new:
        try:
            db_path.chmod(0o600)
        except OSError:
            pass


@contextmanager
def connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    if not db_path.exists():
        init_db(db_path)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _row_to_contact(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["email_verified"] = bool(d.get("email_verified"))
    try:
        d["extra_links"] = json.loads(d.pop("extra_links_json", "{}") or "{}")
    except json.JSONDecodeError:
        d["extra_links"] = {}
    try:
        d["extra_comments"] = json.loads(d.pop("extra_comments_json", "{}") or "{}")
    except json.JSONDecodeError:
        d["extra_comments"] = {}
    return d


def _row_to_draft(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        paragraphs = json.loads(d.pop("paragraphs_json", "[]") or "[]")
    except json.JSONDecodeError:
        paragraphs = []
    return {
        "slug": d["slug"],
        "contact_id": d["contact_id"],
        "template": d["template"],
        "to": d["to_addr"],
        "subject": d["subject"],
        "title": d["title"],
        "subtitle": d["subtitle"],
        "salutation": d["salutation"],
        "paragraphs": paragraphs,
        "closing": d["closing"],
        "include_signature_image": bool(d["include_signature_image"]),
        "footer_style": d["footer_style"],
        "updated_at": d["updated_at"],
    }


def _row_to_scheduled(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        bcc = json.loads(d.pop("bcc_json", "[]") or "[]")
    except json.JSONDecodeError:
        bcc = []
    try:
        note = json.loads(d.pop("note_json", "{}") or "{}")
    except json.JSONDecodeError:
        note = {}
    out: dict[str, Any] = {
        "id": d["id"],
        "contact_id": d["contact_id"],
        "slug": d["slug"],
        "status": d["status"],
        "send_at": d["send_at"],
        "sending_started_at": d["sending_started_at"],
        "sent_at": d["sent_at"],
        "cancelled_at": d["cancelled_at"],
        "created_at": d["created_at"],
        "template": d["template"],
        "from_email": d["from_email"],
        "from_name": d["from_name"],
        "to": d["to_addr"],
        "bcc": bcc,
        "subject": d["subject"],
        "is_test": bool(d["is_test"]),
        "eml_file": d["eml_file"],
        "sent_eml_file": d["sent_eml_file"],
        "note": note,
    }
    if d["error"]:
        out["error"] = d["error"]
    return out


def _row_to_sent(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        bcc = json.loads(d.pop("bcc_json", "[]") or "[]")
    except json.JSONDecodeError:
        bcc = []
    out: dict[str, Any] = {
        "id": d["id"],
        "contact_id": d["contact_id"],
        "slug": d["slug"],
        "scheduled_id": d["scheduled_id"],
        "template": d["template"],
        "from": d["from_email"],
        "to": d["to_addr"],
        "bcc": bcc,
        "subject": d["subject"],
        "is_test": bool(d["is_test"]),
        "status": d["status"],
        "eml_file": d["eml_file"],
        "timestamp": d["sent_at"],
    }
    if d["error"]:
        out["error"] = d["error"]
    return out


# --- Contacts ---

CONTACT_EDITABLE_FIELDS = (
    "name",
    "wave",
    "circle",
    "history",
    "note_idea",
    "note_idea_comment",
    "email",
    "email_verified",
    "address_source",
    "address_source_url",
    "salutation_name",
    "decision",
    "approved_detail",
    "private_notes",
    "private_notes_url",
    "followup_plan",
    "geography",
    "affiliation",
    "position",
    "evidence",
    "evidence_url",
    "connected_date",
    "latest_sample",
    "gmail_url",
    "linkedin_url",
    "birthday",
    "sent_on",
    "follow_up_date",
)


def list_contacts(
    db_path: Path,
    *,
    wave: str = "",
    circle: str = "",
    decision: str = "",
    q: str = "",
    has_email: str = "",
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if wave:
        clauses.append("wave = ?")
        params.append(wave)
    if circle:
        clauses.append("circle = ?")
        params.append(circle)
    if decision:
        clauses.append("decision = ?")
        params.append(decision)
    if has_email == "yes":
        clauses.append("TRIM(email) != ''")
    elif has_email == "no":
        clauses.append("TRIM(email) = ''")
    if q.strip():
        like = f"%{q.strip()}%"
        clauses.append(
            "(name LIKE ? OR email LIKE ? OR affiliation LIKE ? OR position LIKE ? "
            "OR circle LIKE ? OR history LIKE ? OR note_idea LIKE ? OR approved_detail LIKE ? "
            "OR private_notes LIKE ? OR id LIKE ?)"
        )
        params.extend([like] * 10)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        f"SELECT * FROM contacts {where} "
        "ORDER BY CASE wave WHEN 'A' THEN 0 WHEN 'B' THEN 1 WHEN 'C' THEN 2 "
        "WHEN 'Joint' THEN 3 WHEN 'Hold' THEN 4 ELSE 5 END, sort_order ASC, name COLLATE NOCASE ASC"
    )
    with connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_row_to_contact(r) for r in rows]


def contact_summary(db_path: Path) -> dict[str, Any]:
    with connect(db_path) as conn:
        total = conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
        waves = {
            r[0]: r[1]
            for r in conn.execute("SELECT wave, COUNT(*) FROM contacts GROUP BY wave").fetchall()
        }
        decisions = {
            r[0]: r[1]
            for r in conn.execute("SELECT decision, COUNT(*) FROM contacts GROUP BY decision").fetchall()
        }
        circles = [
            {"name": r[0], "count": r[1]}
            for r in conn.execute(
                "SELECT circle, COUNT(*) AS c FROM contacts WHERE TRIM(circle) != '' "
                "GROUP BY circle ORDER BY c DESC, circle ASC"
            ).fetchall()
        ]
        dir_total = conn.execute("SELECT COUNT(*) FROM directory").fetchone()[0]
    return {
        "total": total,
        "waves": waves,
        "decisions": decisions,
        "circles": circles,
        "directory_total": dir_total,
    }


def get_contact(db_path: Path, contact_id: str) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id.strip(),)).fetchone()
    return _row_to_contact(row) if row else None


def create_contact(db_path: Path, data: dict[str, Any]) -> dict[str, Any]:
    name = str(data.get("name") or "").strip()
    if not name:
        raise ValueError("Contact name is required.")
    cid = str(data.get("id") or "").strip() or f"PN{secrets.token_hex(3).upper()}"
    now = now_utc_iso()
    decision = str(data.get("decision") or "Review").strip() or "Review"
    if decision not in VALID_DECISIONS:
        raise ValueError(f"Invalid decision: {decision!r}")
    sal = str(data.get("salutation_name") or name.split()[0]).strip()
    with connect(db_path) as conn:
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
            (
                cid,
                name,
                str(data.get("wave") or "B").strip(),
                str(data.get("circle") or "").strip(),
                str(data.get("history") or "").strip(),
                str(data.get("note_idea") or "").strip(),
                str(data.get("note_idea_comment") or "").strip(),
                str(data.get("email") or "").strip(),
                1 if data.get("email_verified") else 0,
                str(data.get("address_source") or "").strip(),
                str(data.get("address_source_url") or "").strip(),
                sal,
                decision,
                str(data.get("approved_detail") or "").strip(),
                str(data.get("private_notes") or "").strip(),
                str(data.get("private_notes_url") or "").strip(),
                str(data.get("followup_plan") or "").strip(),
                str(data.get("geography") or "").strip(),
                str(data.get("affiliation") or "").strip(),
                str(data.get("position") or "").strip(),
                str(data.get("evidence") or "").strip(),
                str(data.get("evidence_url") or "").strip(),
                str(data.get("connected_date") or "").strip(),
                str(data.get("latest_sample") or "").strip(),
                str(data.get("gmail_url") or "").strip(),
                str(data.get("linkedin_url") or "").strip(),
                str(data.get("birthday") or "").strip(),
                str(data.get("sent_on") or "").strip(),
                str(data.get("follow_up_date") or "").strip(),
                json.dumps(data.get("extra_links") or {}, ensure_ascii=False),
                json.dumps(data.get("extra_comments") or {}, ensure_ascii=False),
                int(data.get("sort_order", 100000)),
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM contacts WHERE id = ?", (cid,)).fetchone()
    return _row_to_contact(row)


def update_contact(db_path: Path, contact_id: str, updates: dict[str, Any]) -> dict[str, Any]:
    cid = contact_id.strip()
    sets: list[str] = []
    params: list[Any] = []
    for field in CONTACT_EDITABLE_FIELDS:
        if field not in updates:
            continue
        val = updates[field]
        if field == "decision":
            sval = str(val or "").strip()
            if sval not in VALID_DECISIONS:
                raise ValueError(f"Invalid decision: {sval!r}")
            sets.append("decision = ?")
            params.append(sval)
        elif field == "email_verified":
            sets.append("email_verified = ?")
            params.append(1 if val else 0)
        elif field == "name":
            sval = str(val or "").strip()
            if not sval:
                raise ValueError("Contact name cannot be empty.")
            sets.append("name = ?")
            params.append(sval)
        else:
            sets.append(f"{field} = ?")
            params.append(str(val or "").strip())

    if not sets:
        existing = get_contact(db_path, cid)
        if existing is None:
            raise FileNotFoundError(f"Contact not found: {cid}")
        return existing

    sets.append("updated_at = ?")
    params.append(now_utc_iso())
    params.append(cid)

    with connect(db_path) as conn:
        cur = conn.execute(f"UPDATE contacts SET {', '.join(sets)} WHERE id = ?", params)
        if cur.rowcount == 0:
            raise FileNotFoundError(f"Contact not found: {cid}")
        row = conn.execute("SELECT * FROM contacts WHERE id = ?", (cid,)).fetchone()
    return _row_to_contact(row)


def mark_contact_outreach(
    db_path: Path,
    contact_id: str,
    *,
    decision: str,
    sent_on: str | None = None,
) -> None:
    if not contact_id or not contact_id.strip():
        return
    cid = contact_id.strip()
    now = now_utc_iso()
    with connect(db_path) as conn:
        if sent_on:
            conn.execute(
                "UPDATE contacts SET decision = ?, sent_on = ?, updated_at = ? WHERE id = ?",
                (decision, sent_on, now, cid),
            )
        else:
            conn.execute(
                "UPDATE contacts SET decision = ?, updated_at = ? WHERE id = ? AND decision != 'Sent'",
                (decision, now, cid),
            )


# --- Directory ---

def list_directory(db_path: Path, *, q: str = "", limit: int = 200) -> list[dict[str, Any]]:
    params: list[Any] = []
    where = ""
    if q.strip():
        like = f"%{q.strip()}%"
        where = "WHERE name LIKE ? OR organization LIKE ? OR role_at_export LIKE ? OR id LIKE ?"
        params.extend([like, like, like, like])
    params.append(max(1, min(limit, 500)))
    with connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM directory {where} ORDER BY connected_date DESC, name COLLATE NOCASE ASC LIMIT ?",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


def promote_directory_entry(db_path: Path, dir_id: str, wave: str = "B") -> dict[str, Any]:
    did = dir_id.strip()
    with connect(db_path) as conn:
        drow = conn.execute("SELECT * FROM directory WHERE id = ?", (did,)).fetchone()
        if not drow:
            raise FileNotFoundError(f"Directory entry not found: {did}")
        existing = conn.execute("SELECT * FROM contacts WHERE id = ?", (did,)).fetchone()
        if existing:
            conn.execute(
                "UPDATE directory SET promoted_contact_id = ?, updated_at = ? WHERE id = ?",
                (did, now_utc_iso(), did),
            )
            return _row_to_contact(existing)

        now = now_utc_iso()
        name = str(drow["name"]).strip()
        sal = name.split()[0] if name else ""
        conn.execute(
            """
            INSERT INTO contacts (
                id, name, wave, circle, email, salutation_name, decision,
                affiliation, position, connected_date, linkedin_url,
                address_source, sort_order, created_at, updated_at
            ) VALUES (?, ?, ?, '', ?, ?, 'Review', ?, ?, ?, ?, 'LinkedIn Directory', 90000, ?, ?)
            """,
            (
                did,
                name,
                wave,
                str(drow["export_email"] or "").strip(),
                sal,
                str(drow["organization"] or "").strip(),
                str(drow["role_at_export"] or "").strip(),
                str(drow["connected_date"] or "").strip(),
                str(drow["linkedin_url"] or "").strip(),
                now,
                now,
            ),
        )
        conn.execute(
            "UPDATE directory SET promoted_contact_id = ?, updated_at = ? WHERE id = ?",
            (did, now, did),
        )
        crow = conn.execute("SELECT * FROM contacts WHERE id = ?", (did,)).fetchone()
    return _row_to_contact(crow)


# --- Drafts ---

def list_drafts(db_path: Path) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM drafts ORDER BY updated_at DESC, slug ASC").fetchall()
    return [_row_to_draft(r) for r in rows]


def get_draft(db_path: Path, slug: str) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM drafts WHERE slug = ?", (slug,)).fetchone()
    return _row_to_draft(row) if row else None


def save_draft(db_path: Path, note: dict[str, Any]) -> dict[str, Any]:
    now = now_utc_iso()
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO drafts (
                slug, contact_id, template, to_addr, subject, title, subtitle,
                salutation, paragraphs_json, closing, include_signature_image,
                footer_style, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(slug) DO UPDATE SET
                contact_id = excluded.contact_id,
                template = excluded.template,
                to_addr = excluded.to_addr,
                subject = excluded.subject,
                title = excluded.title,
                subtitle = excluded.subtitle,
                salutation = excluded.salutation,
                paragraphs_json = excluded.paragraphs_json,
                closing = excluded.closing,
                include_signature_image = excluded.include_signature_image,
                footer_style = excluded.footer_style,
                updated_at = excluded.updated_at
            """,
            (
                note["slug"],
                str(note.get("contact_id") or "").strip(),
                note["template"],
                note.get("to", ""),
                note.get("subject", ""),
                note.get("title", ""),
                note.get("subtitle", ""),
                note.get("salutation", ""),
                json.dumps(note.get("paragraphs", []), ensure_ascii=False),
                note.get("closing", ""),
                1 if note.get("include_signature_image", True) else 0,
                note.get("footer_style", "personal"),
                now,
            ),
        )
        row = conn.execute("SELECT * FROM drafts WHERE slug = ?", (note["slug"],)).fetchone()
    return _row_to_draft(row)


def delete_draft(db_path: Path, slug: str) -> bool:
    with connect(db_path) as conn:
        cur = conn.execute("DELETE FROM drafts WHERE slug = ?", (slug,))
        return cur.rowcount > 0


# --- Scheduled jobs ---

def insert_scheduled_job(db_path: Path, job: dict[str, Any]) -> dict[str, Any]:
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO scheduled_jobs (
                id, contact_id, slug, status, send_at, sending_started_at, sent_at,
                cancelled_at, created_at, template, from_email, from_name, to_addr,
                bcc_json, subject, is_test, eml_file, sent_eml_file, note_json, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job["id"],
                str(job.get("contact_id") or "").strip(),
                str(job.get("slug") or ""),
                job.get("status", "scheduled"),
                job["send_at"],
                str(job.get("sending_started_at") or ""),
                str(job.get("sent_at") or ""),
                str(job.get("cancelled_at") or ""),
                job["created_at"],
                str(job.get("template") or ""),
                str(job.get("from_email") or ""),
                str(job.get("from_name") or ""),
                str(job.get("to") or ""),
                json.dumps(job.get("bcc") or [], ensure_ascii=False),
                str(job.get("subject") or ""),
                1 if job.get("is_test") else 0,
                str(job.get("eml_file") or ""),
                str(job.get("sent_eml_file") or ""),
                json.dumps(job.get("note") or {}, ensure_ascii=False),
                str(job.get("error") or ""),
            ),
        )
        row = conn.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (job["id"],)).fetchone()
    return _row_to_scheduled(row)


def list_scheduled_jobs(db_path: Path, *, contact_id: str = "") -> list[dict[str, Any]]:
    params: list[Any] = []
    where = ""
    if contact_id.strip():
        where = "WHERE contact_id = ?"
        params.append(contact_id.strip())
    with connect(db_path) as conn:
        rows = conn.execute(f"SELECT * FROM scheduled_jobs {where}", params).fetchall()
    jobs = [_row_to_scheduled(r) for r in rows]
    status_rank = {"scheduled": 0, "sending": 1, "failed": 2, "sent": 3, "cancelled": 4}
    upcoming = [j for j in jobs if j.get("status") in ("scheduled", "sending")]
    upcoming.sort(key=lambda j: (status_rank.get(j["status"], 9), j.get("send_at", "")))
    past = [j for j in jobs if j.get("status") not in ("scheduled", "sending")]
    past.sort(key=lambda j: j.get("send_at", ""), reverse=True)
    past.sort(key=lambda j: status_rank.get(j.get("status", ""), 9))
    return upcoming + past


def get_scheduled_job(db_path: Path, job_id: str) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_scheduled(row) if row else None


def update_scheduled_job(db_path: Path, job_id: str, **fields: Any) -> dict[str, Any]:
    allowed = {
        "status",
        "sending_started_at",
        "sent_at",
        "cancelled_at",
        "sent_eml_file",
        "error",
    }
    sets: list[str] = []
    params: list[Any] = []
    for k, v in fields.items():
        if k not in allowed:
            continue
        sets.append(f"{k} = ?")
        params.append(str(v or ""))
    params.append(job_id)
    with connect(db_path) as conn:
        cur = conn.execute(f"UPDATE scheduled_jobs SET {', '.join(sets)} WHERE id = ?", params)
        if cur.rowcount == 0:
            raise FileNotFoundError(f"Scheduled job not found: {job_id}")
        row = conn.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_scheduled(row)


def delete_scheduled_job_row(db_path: Path, job_id: str) -> bool:
    with connect(db_path) as conn:
        cur = conn.execute("DELETE FROM scheduled_jobs WHERE id = ?", (job_id,))
        return cur.rowcount > 0


# --- Sent messages ---

def insert_sent_message(db_path: Path, entry: dict[str, Any]) -> dict[str, Any]:
    sent_at = str(entry.get("timestamp") or now_utc_iso())
    with connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO sent_messages (
                contact_id, slug, scheduled_id, template, from_email, to_addr,
                bcc_json, subject, is_test, status, eml_file, error, sent_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(entry.get("contact_id") or "").strip(),
                str(entry.get("slug") or ""),
                str(entry.get("scheduled_id") or ""),
                str(entry.get("template") or ""),
                str(entry.get("from") or ""),
                str(entry.get("to") or ""),
                json.dumps(entry.get("bcc") or [], ensure_ascii=False),
                str(entry.get("subject") or ""),
                1 if entry.get("is_test") else 0,
                str(entry.get("status") or "sent"),
                str(entry.get("eml_file") or ""),
                str(entry.get("error") or ""),
                sent_at,
            ),
        )
        row = conn.execute("SELECT * FROM sent_messages WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_sent(row)


def list_sent_messages(
    db_path: Path,
    *,
    limit: int = 100,
    contact_id: str = "",
) -> list[dict[str, Any]]:
    params: list[Any] = []
    where = ""
    if contact_id.strip():
        where = "WHERE contact_id = ?"
        params.append(contact_id.strip())
    params.append(max(1, min(limit, 500)))
    with connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM sent_messages {where} ORDER BY sent_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
    return [_row_to_sent(r) for r in rows]


# --- Plain-text SQL snapshot dump & restore ---

def dump_sql(db_path: Path, sql_out_path: Path) -> Path:
    init_db(db_path)
    sql_out_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        dump_text = "\n".join(conn.iterdump()) + "\n"
    finally:
        conn.close()

    fd, tmp_name = tempfile.mkstemp(
        dir=str(sql_out_path.parent),
        prefix=".db-dump-",
        suffix=".sql.tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(dump_text)
        tmp_path.replace(sql_out_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return sql_out_path


def restore_from_sql(sql_path: Path, db_path: Path, *, overwrite: bool = False) -> Path:
    if not sql_path.is_file():
        raise FileNotFoundError(f"SQL snapshot not found: {sql_path}")
    if db_path.exists() and not overwrite:
        raise FileExistsError(f"Database already exists: {db_path} (pass overwrite=True to replace)")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(db_path.parent), prefix=".restore-", suffix=".db")
    os.close(fd)
    tmp_db = Path(tmp_name)
    try:
        os.chmod(tmp_db, 0o600)
        conn = sqlite3.connect(str(tmp_db))
        try:
            conn.executescript(sql_path.read_text(encoding="utf-8"))
            conn.execute("PRAGMA journal_mode = WAL")
            conn.commit()
        finally:
            conn.close()
        for suffix in ("-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)
        tmp_db.replace(db_path)
        os.chmod(db_path, 0o600)
    except Exception:
        tmp_db.unlink(missing_ok=True)
        raise
    return db_path
