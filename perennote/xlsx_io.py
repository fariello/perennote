"""Lossless Excel (.xlsx) import and export for Perennote (preserving hyperlinks and comments)."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

from . import db as db_mod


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
        return val.date().isoformat()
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


def import_workbook(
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
        if "Contacts" in wb.sheetnames:
            ws = wb["Contacts"]
            hdr_row, hmap = _find_header_row(ws, ("contact",))

            def col_for(*names: str) -> int | None:
                for n in names:
                    if n.lower() in hmap:
                        return hmap[n.lower()]
                return None

            c_name = col_for("contact")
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
            c_followup = col_for("january conversation (private)", "followup plan", "follow-up plan")
            c_geo = col_for("geography clue", "geography")
            c_affil = col_for("affiliation in source", "affiliation")
            c_pos = col_for("position in export", "position")
            c_evid = col_for("evidence")
            c_conn = col_for("connected")
            c_latest = col_for("latest sample")
            c_email_rec = col_for("email record")
            c_profile = col_for("profile")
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
            hdr_row, hmap = _find_header_row(ws, ("contact",))

            def dcol(*names: str) -> int | None:
                for n in names:
                    if n.lower() in hmap:
                        return hmap[n.lower()]
                return None

            c_name = dcol("contact")
            c_status = dcol("status at import")
            c_org = dcol("organization")
            c_role = dcol("role at export")
            c_conn = dcol("connected")
            c_msgs = dcol("messages out / in")
            c_end = dcol("endorsed you / by you")
            c_prof = dcol("profile")
            c_id = dcol("id")
            c_email = dcol("export email to check")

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


def export_workbook(db_path: Path, out_path: Path) -> Path:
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
