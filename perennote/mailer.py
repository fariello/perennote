"""Email rendering, RFC 5322 MIME construction, SMTP sending, and scheduling for Perennote."""

from __future__ import annotations

import base64
import fcntl
import html
import json
import os
import re
import secrets
import smtplib
import ssl
import sys
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formataddr, formatdate, getaddresses, make_msgid, parseaddr
from pathlib import Path
from typing import Any

from . import config as cfg_mod
from . import db as db_mod

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
STALE_SENDING_TIMEOUT = timedelta(minutes=15)

CATEGORIES = [
    {"id": "holiday", "label": "Holiday"},
    {"id": "birthday", "label": "Birthday"},
    {"id": "thanks", "label": "Thanks"},
    {"id": "personal", "label": "Personal"},
]
CATEGORY_ORDER = {c["id"]: idx for idx, c in enumerate(CATEGORIES)}
TEMPLATE_ALIASES = {
    "holiday": "holiday-classic",
    "birthday": "birthday-cake",
    "thanks": "thanks-classic",
    "personal": "personal-correspondence",
    "general": "personal-correspondence",
}

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
EMBLEM_FILE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}\.png$")
EML_FILE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\.eml$")
JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{3,80}$")
EMAIL_RE = re.compile(r"^[^@\s<>\"']+@[^@\s<>\"']+\.[^@\s<>\"']+$")


def current_month_year(now: datetime | None = None) -> str:
    dt = now or datetime.now()
    return dt.strftime("%B %Y")


def resolve_template_defaults(
    data: dict[str, Any],
    *,
    location: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    resolved = dict(data)
    month_year = current_month_year(now)
    loc = location.strip()
    subtitle = str(resolved.get("default_subtitle") or "")
    if "{location}" in subtitle:
        if loc:
            subtitle = subtitle.replace("{location}", loc)
        else:
            subtitle = subtitle.replace("{location} · ", "").replace("{location}", "")
    if "{month_year}" in subtitle:
        subtitle = subtitle.replace("{month_year}", month_year)
    resolved["default_subtitle"] = subtitle.strip()
    return resolved


def resolve_emblem_path(
    emblem_name: str | None,
    assets_dir: Path = cfg_mod.ASSETS_DIR,
) -> Path | None:
    if not emblem_name or not EMBLEM_FILE_RE.match(emblem_name):
        return None
    candidate = assets_dir / emblem_name
    return candidate if candidate.is_file() else None


def validate_slug(slug: str) -> str:
    cleaned = slug.strip().lower()
    if not SLUG_RE.match(cleaned):
        raise ValueError(
            "Invalid slug: use 1-64 lowercase letters, digits, or hyphens "
            "(starting with a letter or digit)."
        )
    return cleaned


def sanitize_header(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if "\r" in cleaned or "\n" in cleaned:
        raise ValueError(f"Invalid {field_name}: line breaks are not allowed.")
    return cleaned


def validate_email_address(raw: str, field_name: str = "email") -> str:
    cleaned = sanitize_header(raw, field_name)
    _, addr = parseaddr(cleaned)
    if not addr or not EMAIL_RE.match(addr):
        raise ValueError(f"Invalid {field_name} address: {raw!r}")
    return addr


def format_recipient_header(raw: str, field_name: str = "to") -> str:
    cleaned = sanitize_header(raw, field_name)
    display_name, addr = parseaddr(cleaned)
    if not addr or not EMAIL_RE.match(addr):
        raise ValueError(f"Invalid {field_name} address: {raw!r}")
    clean_name = display_name.strip()
    return formataddr((clean_name, addr)) if clean_name else addr


def parse_email_list(raw: str | list[str] | None, field_name: str = "bcc") -> list[str]:
    if not raw:
        return []
    raw_items = raw if isinstance(raw, list) else [raw]
    sanitized_items: list[str] = []
    for item in raw_items:
        s = sanitize_header(str(item), field_name)
        if s:
            sanitized_items.append(s)
    if not sanitized_items:
        return []

    parsed = getaddresses(sanitized_items)
    if not parsed:
        raise ValueError(f"Invalid {field_name} address list: {raw!r}")
    result: list[str] = []
    seen: set[str] = set()
    for _display, addr in parsed:
        clean_addr = addr.strip()
        if not clean_addr or not EMAIL_RE.match(clean_addr):
            raise ValueError(f"Invalid {field_name} address in {raw!r}")
        key = clean_addr.lower()
        if key not in seen:
            seen.add(key)
            result.append(clean_addr)
    return result


def load_templates(
    templates_dir: Path = cfg_mod.TEMPLATES_DIR,
    *,
    location: str = "",
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not templates_dir.is_dir():
        return items
    for path in sorted(templates_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Template JSON must be an object.")
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            sys.stderr.write(f"[perennote] Skipping invalid template {path.name}: {exc}\n")
            continue
        data.setdefault("id", path.stem)
        data.setdefault("category", path.stem.split("-", 1)[0])
        data.setdefault("order", 99)
        items.append(resolve_template_defaults(data, location=location, now=now))
    items.sort(
        key=lambda t: (
            CATEGORY_ORDER.get(t.get("category", ""), 99),
            int(t.get("order", 99)),
            t.get("name", t["id"]),
        )
    )
    return items


def get_template(
    template_id: str,
    templates_dir: Path = cfg_mod.TEMPLATES_DIR,
    *,
    location: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    tid = validate_slug(template_id)
    tid = TEMPLATE_ALIASES.get(tid, tid)
    path = templates_dir / f"{tid}.json"
    if not path.is_file():
        raise FileNotFoundError(f"Template not found: {tid}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Template {tid} must be a JSON object.")
    data.setdefault("id", tid)
    data.setdefault("category", tid.split("-", 1)[0])
    return resolve_template_defaults(data, location=location, now=now)


def normalize_note(
    raw: dict[str, Any],
    *,
    slug: str | None = None,
    validate_slug_strict: bool = True,
    default_footer: str = "personal",
) -> dict[str, Any]:
    template_id = str(raw.get("template") or "holiday-classic").strip().lower()
    if not SLUG_RE.match(template_id):
        template_id = "holiday-classic"
    template_id = TEMPLATE_ALIASES.get(template_id, template_id)

    paragraphs_raw = raw.get("paragraphs")
    if isinstance(paragraphs_raw, str):
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", paragraphs_raw.strip()) if p.strip()]
    elif isinstance(paragraphs_raw, list):
        paragraphs = [str(p).strip() for p in paragraphs_raw if str(p).strip()]
    else:
        paragraphs = []

    raw_slug = slug if slug is not None else str(raw.get("slug") or "")
    if validate_slug_strict:
        clean_slug = validate_slug(raw_slug) if raw_slug.strip() else ""
    else:
        clean_slug = raw_slug.strip().lower()

    footer_style = str(raw.get("footer_style") or default_footer).strip().lower() or default_footer

    return {
        "slug": clean_slug,
        "contact_id": str(raw.get("contact_id") or "").strip(),
        "template": template_id,
        "to": sanitize_header(str(raw.get("to") or ""), "to"),
        "subject": sanitize_header(str(raw.get("subject") or ""), "subject"),
        "title": str(raw.get("title") or "").strip(),
        "subtitle": str(raw.get("subtitle") or "").strip(),
        "salutation": str(raw.get("salutation") or "").strip(),
        "paragraphs": paragraphs,
        "closing": str(raw.get("closing") or "").strip(),
        "include_signature_image": bool(raw.get("include_signature_image", True)),
        "footer_style": footer_style,
    }


def _render_paragraph_html(text: str, bottom_px: int) -> str:
    lines = [html.escape(line) for line in text.strip().splitlines()]
    inner = "<br>".join(lines)
    return f'<p style="margin:0 0 {bottom_px}px;padding:0;">{inner}</p>'


def _render_footer_html(
    footer_spec: dict[str, Any] | None,
    footer_rule: str,
    from_email: str,
) -> str:
    if not footer_spec:
        return ""
    name = html.escape(str(footer_spec.get("name") or "").strip())
    lines = [html.escape(str(line).strip()) for line in (footer_spec.get("lines") or []) if str(line).strip()]
    links = footer_spec.get("links") or []
    if not name and not lines and not links:
        return ""

    blocks: list[str] = []
    if name or lines:
        head_parts: list[str] = []
        if name:
            head_parts.append(
                f'<strong style="font-family:Georgia,\'Times New Roman\',serif;'
                f'font-weight:bold;font-size:18px;line-height:1.45;color:#1c4256;">{name}</strong>'
            )
        head_parts.extend(lines)
        margin_b = "6px" if not lines else "8px"
        blocks.append(f'<p style="margin:0 0 {margin_b};padding:0;">{"<br>\n".join(head_parts)}</p>')

    if links:
        # Support optional row grouping (list of lists) or single flat list of link dicts
        link_rows: list[list[dict[str, Any]]]
        if links and isinstance(links[0], list):
            link_rows = links
        else:
            link_rows = [links]

        rendered_rows: list[str] = []
        for row in link_rows:
            anchors: list[str] = []
            for item in row:
                raw_label = str(item.get("label") or "").replace("{from_email}", from_email)
                raw_href = str(item.get("href") or "").replace("{from_email}", from_email)
                label_esc = html.escape(raw_label.replace("\r", "").replace("\n", ""))
                href_esc = html.escape(raw_href.replace("\r", "").replace("\n", ""), quote=True)
                deco = "underline" if item.get("underline") else "none"
                anchors.append(
                    f'<a href="{href_esc}" style="color:#214f69;text-decoration:{deco};white-space:nowrap;">{label_esc}</a>'
                )
            if anchors:
                rendered_rows.append(" &nbsp;&middot;&nbsp; ".join(anchors))
        if rendered_rows:
            blocks.append(f'<p style="margin:0;padding:0;">{"<br>\n".join(rendered_rows)}</p>')

    return (
        f'\n<div style="margin-top:17px;border-top:1px solid {footer_rule};padding-top:16px;'
        'font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.52;color:#40586a;">\n'
        + "\n".join(blocks)
        + "\n</div>"
    )


def _render_footer_text(footer_spec: dict[str, Any] | None, from_email: str) -> str:
    if not footer_spec:
        return ""
    name = str(footer_spec.get("name") or "").strip()
    lines = [str(line).strip() for line in (footer_spec.get("lines") or []) if str(line).strip()]
    links = footer_spec.get("links") or []
    if not name and not lines and not links:
        return ""

    out_lines = ["--"]
    if name:
        out_lines.append(name)
    out_lines.extend(lines)

    if links:
        link_rows = links if isinstance(links[0], list) else [links]
        for row in link_rows:
            parts: list[str] = []
            for item in row:
                label = str(item.get("label") or "").replace("{from_email}", from_email).strip()
                href = str(item.get("href") or "").replace("{from_email}", from_email).strip()
                if href.startswith("http://") or href.startswith("https://"):
                    parts.append(f"{label} ({href})")
                else:
                    parts.append(label)
            if parts:
                out_lines.append(" · ".join(parts))
    return "\n".join(out_lines)


def build_card_html(
    note: dict[str, Any],
    template: dict[str, Any],
    profile: dict[str, Any],
    *,
    img_src: str | None = None,
    paper_bg_src: str | None = None,
    emblem_src: str | None = None,
    from_email: str | None = None,
) -> str:
    style = template.get("style", {})
    outer_bg = style.get("outer_bg", "#edf1f2")
    card_bg = style.get("card_bg", "#faf6ec")
    top_border = style.get("top_border", "#184e45")
    bottom_border = style.get("bottom_border", "#b09a69")
    inner_frame = style.get("inner_frame")
    rule_color = style.get("rule_color", "#c6aa72")
    ornament_side = style.get("ornament_side", "&#10022;")
    ornament_side_color = style.get("ornament_side_color", "#246053")
    ornament_center = style.get("ornament_center", "&#10052;&#65038;")
    ornament_center_color = style.get("ornament_center_color", "#9c712f")
    title_color = style.get("title_color", "#882d3d")
    title_font_style = "italic" if style.get("title_italic", True) else "normal"
    subtitle_color = style.get("subtitle_color", "#245448")
    body_color = style.get("body_color", "#203746")
    footer_rule = style.get("footer_rule", "#c6b38b")

    effective_from = (from_email or "").strip() or str(profile.get("from_email") or "you@example.com")
    sig_name = str(profile.get("signature_name") or profile.get("from_name") or "Sender")

    title_text = note.get("title") or template.get("default_title", "Warm Regards")
    subtitle_raw = note.get("subtitle") if note.get("subtitle") is not None else template.get("default_subtitle", "")
    title = html.escape(title_text)
    subtitle = re.sub(
        r"([A-Z][a-z]+) (\d{4})",
        r"\1&nbsp;\2",
        html.escape(subtitle_raw).replace(" · ", " &nbsp;&middot;&nbsp; "),
    )

    body_blocks: list[str] = []
    salutation = (note.get("salutation") or "").strip()
    if salutation:
        body_blocks.append(_render_paragraph_html(salutation, 16))

    paragraphs = [p.strip() for p in note.get("paragraphs", []) if p.strip()]
    for idx, para in enumerate(paragraphs):
        spacing = 21 if idx == len(paragraphs) - 1 else 16
        body_blocks.append(_render_paragraph_html(para, spacing))

    closing = (note.get("closing") or "").strip()
    if closing:
        body_blocks.append(_render_paragraph_html(closing, 5))

    letter_html = "\n".join(body_blocks)
    subject_escaped = html.escape(note.get("subject") or template.get("default_subject", "Greetings"))

    footers = profile.get("footers") or {}
    footer_key = str(note.get("footer_style") or profile.get("default_footer") or "personal").strip().lower()
    footer_spec = footers.get(footer_key)

    sig_html = ""
    if note.get("include_signature_image", True) and img_src:
        sig_html = (
            '\n<p style="margin:9px 0 0;padding:0 0 0 36px;line-height:1;">'
            f'<img src="{img_src}" alt="{html.escape(sig_name)}" width="180" height="67" border="0" '
            'style="display:block;border:0;outline:none;text-decoration:none;width:180px;height:67px;max-width:100%;">'
            "</p>"
        )
    elif footer_key == "none" or not footer_spec:
        sig_html = f'\n<p style="margin:8px 0 0;padding:0 0 0 36px;">{html.escape(sig_name)}</p>'

    footer_html = _render_footer_html(footer_spec, footer_rule, effective_from)

    if subtitle_raw.strip():
        subtitle_row = (
            f'<tr>\n<td colspan="3" align="center" style="font-family:Georgia,\'Times New Roman\',serif;'
            f'font-size:15px;line-height:1.5;text-align:center;color:{subtitle_color};padding-bottom:25px;">'
            f"{subtitle}</td>\n</tr>"
        )
    else:
        subtitle_row = '<tr><td colspan="3" style="padding-bottom:18px;"></td></tr>'

    paper_attr = f' background="{paper_bg_src}"' if paper_bg_src else ""
    paper_css = (
        f"background-color:{card_bg};background-image:url('{paper_bg_src}');"
        "background-repeat:repeat;background-size:160px 160px;"
        if paper_bg_src
        else f"background-color:{card_bg};"
    )

    if emblem_src:
        ew = int(style.get("emblem_width", 168))
        eh = int(style.get("emblem_height", 73))
        ealt = html.escape(str(style.get("emblem_alt", "")))
        ornament_row = (
            '<tr>\n'
            '<td colspan="3" align="center" style="text-align:center;padding:0 0 4px;">'
            f'<img src="{emblem_src}" alt="{ealt}" width="{ew}" height="{eh}" border="0" '
            f'style="display:block;margin:0 auto;border:0;outline:none;text-decoration:none;width:{ew}px;height:{eh}px;max-width:100%;">'
            '</td>\n</tr>'
        )
    else:
        ornament_row = (
            '<tr>\n'
            f'<td width="33%" style="vertical-align:middle;width:33%;"><div style="border-top:1px solid {rule_color};line-height:1px;font-size:1px;">&nbsp;</div></td>\n'
            f'<td width="34%" align="center" style="white-space:nowrap;text-align:center;padding:0 6px;font-family:\'Segoe UI Symbol\',\'Apple Symbols\',\'DejaVu Sans\',sans-serif;font-size:16px;line-height:1.2;color:{ornament_center_color};"><span style="color:{ornament_side_color};">{ornament_side}</span>&nbsp; <span style="font-size:28px;vertical-align:middle;">{ornament_center}</span> &nbsp;<span style="color:{ornament_side_color};">{ornament_side}</span></td>\n'
            f'<td width="33%" style="vertical-align:middle;width:33%;"><div style="border-top:1px solid {rule_color};line-height:1px;font-size:1px;">&nbsp;</div></td>\n'
            '</tr>'
        )

    inner_content = f"""<table role="presentation" cellspacing="0" cellpadding="0" border="0" width="100%" style="width:100%;border-collapse:collapse;">
{ornament_row}
<tr>
<td colspan="3" align="center" style="font-family:Georgia,'Times New Roman',serif;font-style:{title_font_style};font-size:32px;line-height:1.2;color:{title_color};text-align:center;padding:6px 0 5px;">{title}</td>
</tr>
{subtitle_row}
</table>
{letter_html}{sig_html}{footer_html}"""

    if inner_frame:
        card_body = (
            f'<td class="frame-outer" bgcolor="{card_bg}"{paper_attr} style="padding:16px;{paper_css}">\n'
            f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="width:100%;border-collapse:collapse;border:1px solid {inner_frame};">\n'
            '<tr>\n'
            f'<td class="card-pad" style="padding:22px 32px 24px 32px;font-family:Georgia,\'Times New Roman\',serif;color:{body_color};font-size:18px;line-height:1.52;">\n'
            f"{inner_content}\n"
            "</td>\n</tr>\n</table>\n</td>"
        )
    else:
        card_body = (
            f'<td class="card-pad" bgcolor="{card_bg}"{paper_attr} style="padding:25px 44px 28px 44px;{paper_css}font-family:Georgia,\'Times New Roman\',serif;color:{body_color};font-size:18px;line-height:1.52;">\n'
            f"{inner_content}\n"
            "</td>"
        )

    return f"""<!DOCTYPE html>
<html lang="en" xmlns="http://www.w3.org/1999/xhtml">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="X-UA-Compatible" content="IE=edge">
<title>{subject_escaped}</title>
<style>
@media only screen and (max-width: 480px) {{
  .frame-outer {{ padding: 10px !important; }}
  .card-pad {{ padding: 20px 18px 22px 18px !important; }}
}}
</style>
</head>
<body style="margin:0;padding:0;background-color:{outer_bg};-webkit-text-size-adjust:100%;-ms-text-size-adjust:100%;">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" bgcolor="{outer_bg}" style="width:100%;background-color:{outer_bg};border-collapse:collapse;">
<tr>
<td align="center" style="padding:28px 12px;">
<!--[if mso]>
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="604" align="center" style="width:604px;">
<tr><td>
<![endif]-->
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" bgcolor="{card_bg}"{paper_attr} style="width:100%;max-width:604px;{paper_css}border-collapse:collapse;border-top:3px solid {top_border};border-bottom:1px solid {bottom_border};border-left:1px solid #e4dccb;border-right:1px solid #e4dccb;box-shadow:0 6px 24px rgba(24,42,54,0.08);">
<tr>
{card_body}
</tr>
</table>
<!--[if mso]>
</td></tr>
</table>
<![endif]-->
</td>
</tr>
</table>
</body>
</html>
"""


def build_plain_text(
    note: dict[str, Any],
    profile: dict[str, Any],
    *,
    from_email: str | None = None,
) -> str:
    effective_from = (from_email or "").strip() or str(profile.get("from_email") or "you@example.com")
    sig_name = str(profile.get("signature_name") or profile.get("from_name") or "Sender")

    parts: list[str] = []
    salutation = (note.get("salutation") or "").strip()
    if salutation:
        parts.append(salutation)
    for para in note.get("paragraphs", []):
        if para.strip():
            parts.append(para.strip())
    closing = (note.get("closing") or "").strip()
    if closing:
        parts.append(f"{closing}\n{sig_name}")
    else:
        parts.append(sig_name)

    footers = profile.get("footers") or {}
    footer_key = str(note.get("footer_style") or profile.get("default_footer") or "personal").strip().lower()
    footer_text = _render_footer_text(footers.get(footer_key), effective_from)
    if footer_text:
        parts.append(footer_text)
    return "\n\n".join(parts) + "\n"


def png_data_uri(png_path: Path) -> str:
    b64 = base64.b64encode(png_path.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def build_message(
    note: dict[str, Any],
    template: dict[str, Any],
    profile: dict[str, Any],
    *,
    to_addr: str,
    from_email: str | None = None,
    from_name: str | None = None,
    signature_png: Path | None = None,
    linen_png: Path | None = None,
    assets_dir: Path = cfg_mod.ASSETS_DIR,
    subject_override: str | None = None,
) -> EmailMessage:
    clean_from_email = validate_email_address(
        from_email or str(profile.get("from_email") or ""),
        "from_email",
    )
    clean_from_name = sanitize_header(
        from_name or str(profile.get("from_name") or ""),
        "from_name",
    )
    clean_to_header = format_recipient_header(to_addr, "to")
    subject = sanitize_header(
        subject_override or note.get("subject") or template.get("default_subject", "Greetings"),
        "subject",
    )

    msg = EmailMessage()
    msg["From"] = formataddr((clean_from_name, clean_from_email))
    msg["To"] = clean_to_header
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    domain = clean_from_email.split("@", 1)[1]
    msg["Message-ID"] = make_msgid(domain=domain)

    plain_text = build_plain_text(note, profile, from_email=clean_from_email)
    msg.set_content(plain_text, charset="utf-8")

    sig_cid: str | None = None
    if note.get("include_signature_image", True) and signature_png and signature_png.is_file():
        sig_cid = make_msgid(domain=domain)

    resolved_linen = linen_png if linen_png is not None else (assets_dir / "linen.png")
    linen_cid: str | None = (
        make_msgid(domain=domain) if resolved_linen and resolved_linen.is_file() else None
    )

    emblem_path = resolve_emblem_path(template.get("style", {}).get("emblem_png"), assets_dir)
    emblem_cid: str | None = make_msgid(domain=domain) if emblem_path else None

    html_body = build_card_html(
        note,
        template,
        profile,
        img_src=f"cid:{sig_cid[1:-1]}" if sig_cid else None,
        paper_bg_src=f"cid:{linen_cid[1:-1]}" if linen_cid else None,
        emblem_src=f"cid:{emblem_cid[1:-1]}" if emblem_cid else None,
        from_email=clean_from_email,
    )
    msg.add_alternative(html_body, subtype="html", charset="utf-8")
    html_part = msg.get_payload()[1]

    if sig_cid and signature_png:
        html_part.add_related(
            signature_png.read_bytes(),
            maintype="image",
            subtype="png",
            cid=sig_cid,
            filename="signature.png",
            disposition="inline",
        )
    if linen_cid and resolved_linen:
        html_part.add_related(
            resolved_linen.read_bytes(),
            maintype="image",
            subtype="png",
            cid=linen_cid,
            filename="linen-paper.png",
            disposition="inline",
        )
    if emblem_cid and emblem_path:
        html_part.add_related(
            emblem_path.read_bytes(),
            maintype="image",
            subtype="png",
            cid=emblem_cid,
            filename=emblem_path.name,
            disposition="inline",
        )
    return msg


def get_configured_app_password(smtp_env_path: Path | None = cfg_mod.DEFAULT_SMTP_ENV) -> str:
    raw = os.environ.get("GMAIL_APP_PASSWORD", "")
    cleaned = raw.replace(" ", "").strip()
    if cleaned:
        return cleaned
    if smtp_env_path and smtp_env_path.is_file():
        for raw_line in smtp_env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key.strip() == "GMAIL_APP_PASSWORD":
                pw = val.strip().strip('"').strip("'").replace(" ", "")
                if pw:
                    return pw
    return ""


def send_via_gmail_smtp(
    msg: EmailMessage,
    smtp_user: str,
    app_password: str,
    bcc_addrs: list[str] | None = None,
) -> None:
    clean_pw = app_password.replace(" ", "").strip()
    if not clean_pw:
        raise ValueError("Gmail App Password is required.")

    envelope_recipients: list[str] = []
    seen: set[str] = set()
    for header_name in ("To", "Cc"):
        for val in msg.get_all(header_name, []):
            for addr in parse_email_list(str(val), header_name.lower()):
                if addr.lower() not in seen:
                    seen.add(addr.lower())
                    envelope_recipients.append(addr)
    for addr in parse_email_list(bcc_addrs or [], "bcc"):
        if addr.lower() not in seen:
            seen.add(addr.lower())
            envelope_recipients.append(addr)

    if not envelope_recipients:
        raise ValueError("No valid recipient addresses to transmit to.")

    if "Bcc" in msg:
        del msg["Bcc"]

    context = ssl.create_default_context()
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
        server.ehlo()
        server.starttls(context=context)
        server.ehlo()
        server.login(smtp_user, clean_pw)
        server.send_message(msg, from_addr=smtp_user, to_addrs=envelope_recipients)


def validate_eml_filename(filename: str) -> str:
    cleaned = filename.strip()
    if not EML_FILE_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid archive filename: {filename!r}")
    return cleaned


def validate_job_id(job_id: str) -> str:
    cleaned = job_id.strip().lower()
    if not JOB_ID_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid scheduled job ID: {job_id!r}")
    return cleaned


def parse_iso_utc(raw: str) -> datetime:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("send_at timestamp is required.")
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(timezone.utc)


def save_sent_eml(
    msg: EmailMessage,
    *,
    archive_dir: Path,
    slug: str = "",
    to_addr: str = "",
    is_test: bool = False,
) -> str:
    archive_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
    mode = "test" if is_test else "live"
    raw_label = slug.strip().lower() if slug.strip() else parseaddr(to_addr)[1].split("@", 1)[0].lower()
    label = re.sub(r"[^a-z0-9]+", "-", raw_label).strip("-")[:40] or "greeting"

    data = msg.as_bytes()
    counter = 1
    while True:
        candidate = f"{ts}-{mode}-{label}.eml" if counter == 1 else f"{ts}-{mode}-{label}-{counter}.eml"
        out_path = archive_dir / candidate
        try:
            fd = os.open(str(out_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            counter += 1
            continue
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        try:
            os.chmod(out_path, 0o600)
        except OSError:
            pass
        return candidate


def load_eml_bytes(filename: str, archive_dir: Path) -> bytes:
    clean_name = validate_eml_filename(filename)
    path = archive_dir / clean_name
    if not path.is_file():
        raise FileNotFoundError(f"Archived email not found: {clean_name}")
    return path.read_bytes()


def parse_eml_for_view(filename: str, archive_dir: Path) -> dict[str, Any]:
    raw = load_eml_bytes(filename, archive_dir)
    parsed = BytesParser(policy=policy.default).parsebytes(raw)
    html_body = ""
    text_body = ""
    cid_map: dict[str, str] = {}

    for part in parsed.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        cid = part.get("Content-ID")
        if cid and ctype.startswith("image/"):
            payload = part.get_payload(decode=True) or b""
            b64 = base64.b64encode(payload).decode("ascii")
            cid_map[cid.strip("<>")] = f"data:{ctype};base64,{b64}"
        elif ctype == "text/html" and not html_body:
            html_body = part.get_content()
        elif ctype == "text/plain" and not text_body:
            text_body = part.get_content()

    for cid_key, data_uri in cid_map.items():
        html_body = html_body.replace(f"cid:{cid_key}", data_uri)

    return {
        "filename": validate_eml_filename(filename),
        "from": str(parsed.get("From", "")),
        "to": str(parsed.get("To", "")),
        "date": str(parsed.get("Date", "")),
        "subject": str(parsed.get("Subject", "")),
        "html": html_body,
        "text": text_body,
    }


def schedule_message(
    paths: cfg_mod.PerennotePaths,
    msg: EmailMessage,
    *,
    note: dict[str, Any],
    template_id: str,
    from_email: str,
    from_name: str,
    to_addr: str,
    bcc_addrs: list[str],
    send_at_iso: str,
    is_test: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    send_at_utc = parse_iso_utc(send_at_iso)
    ref_now = (now or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
    if (send_at_utc - ref_now).total_seconds() < -60:
        raise ValueError("Scheduled time must be in the future.")

    paths.ensure_dirs()
    ts = send_at_utc.strftime("%Y%m%d-%H%M%S")
    raw_label = (note.get("slug") or parseaddr(to_addr)[1].split("@", 1)[0]).lower()
    label = re.sub(r"[^a-z0-9]+", "-", raw_label).strip("-")[:28] or "greeting"
    job_id = f"{ts}-{label}-{secrets.token_hex(3)}"
    eml_name = f"{job_id}.eml"

    eml_path = paths.scheduled_dir / eml_name
    fd = os.open(str(eml_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(msg.as_bytes())
    try:
        os.chmod(eml_path, 0o600)
    except OSError:
        pass

    record = db_mod.insert_scheduled_job(
        paths.db_path,
        {
            "id": job_id,
            "contact_id": note.get("contact_id", ""),
            "slug": note.get("slug", ""),
            "status": "scheduled",
            "send_at": send_at_utc.isoformat(),
            "created_at": ref_now.isoformat(),
            "template": template_id,
            "from_email": from_email,
            "from_name": from_name,
            "to": to_addr,
            "bcc": bcc_addrs,
            "subject": str(msg["Subject"]),
            "is_test": bool(is_test),
            "eml_file": eml_name,
            "note": note,
        },
    )
    if not is_test and note.get("contact_id"):
        db_mod.mark_contact_outreach(paths.db_path, note["contact_id"], decision="Scheduled")
    return record


def cancel_scheduled(paths: cfg_mod.PerennotePaths, job_id: str) -> dict[str, Any]:
    clean_id = validate_job_id(job_id)
    paths.ensure_dirs()
    lock_path = paths.scheduled_dir / ".dispatch.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            job = db_mod.get_scheduled_job(paths.db_path, clean_id)
            if not job:
                raise FileNotFoundError(f"Scheduled job not found: {clean_id}")
            if job.get("status") != "scheduled":
                raise RuntimeError(f"Cannot cancel job in state {job.get('status')!r}.")
            return db_mod.update_scheduled_job(
                paths.db_path,
                clean_id,
                status="cancelled",
                cancelled_at=db_mod.now_utc_iso(),
            )
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def delete_scheduled(paths: cfg_mod.PerennotePaths, job_id: str) -> None:
    clean_id = validate_job_id(job_id)
    paths.ensure_dirs()
    lock_path = paths.scheduled_dir / ".dispatch.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            job = db_mod.get_scheduled_job(paths.db_path, clean_id)
            if not job:
                raise FileNotFoundError(f"Scheduled job not found: {clean_id}")
            if job.get("status") in ("scheduled", "sending"):
                raise RuntimeError("Cancel a scheduled send before deleting it.")
            db_mod.delete_scheduled_job_row(paths.db_path, clean_id)
            eml_name = job.get("eml_file")
            if eml_name:
                eml_path = paths.scheduled_dir / eml_name
                if eml_path.is_file():
                    eml_path.unlink()
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def dispatch_due_scheduled(
    paths: cfg_mod.PerennotePaths,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    if not paths.db_path.is_file():
        return []
    paths.ensure_dirs()
    ref_now = (now or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
    results: list[dict[str, Any]] = []
    lock_path = paths.scheduled_dir / ".dispatch.lock"

    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            all_jobs = db_mod.list_scheduled_jobs(paths.db_path)

            # Recover stale 'sending' jobs (>15m) to 'failed' without auto-retrying SMTP
            for job in all_jobs:
                if job.get("status") != "sending":
                    continue
                started_raw = job.get("sending_started_at") or job.get("send_at") or ""
                try:
                    started_dt = parse_iso_utc(started_raw)
                except ValueError:
                    started_dt = ref_now - STALE_SENDING_TIMEOUT - timedelta(seconds=1)
                if ref_now - started_dt >= STALE_SENDING_TIMEOUT and not dry_run:
                    recovered = db_mod.update_scheduled_job(
                        paths.db_path,
                        job["id"],
                        status="failed",
                        error="Interrupted while sending; verify Sent folder/inbox before resending.",
                    )
                    results.append(recovered)

            due_jobs: list[dict[str, Any]] = []
            for job in all_jobs:
                if job.get("status") != "scheduled":
                    continue
                try:
                    send_at = parse_iso_utc(str(job.get("send_at", "")))
                except ValueError:
                    continue
                if send_at <= ref_now:
                    due_jobs.append(job)

            if not due_jobs:
                return results
            if dry_run:
                return [{"id": j["id"], "status": "would-send", "to": j.get("to")} for j in due_jobs]

            app_password = get_configured_app_password(paths.smtp_env_path)
            for job in due_jobs:
                job_id = job["id"]
                eml_name = job.get("eml_file") or f"{job_id}.eml"
                eml_path = paths.scheduled_dir / eml_name

                if not app_password:
                    results.append(
                        db_mod.update_scheduled_job(
                            paths.db_path,
                            job_id,
                            status="failed",
                            error="No Gmail App Password configured on server.",
                        )
                    )
                    continue
                if not eml_path.is_file():
                    results.append(
                        db_mod.update_scheduled_job(
                            paths.db_path,
                            job_id,
                            status="failed",
                            error=f"Scheduled .eml file missing: {eml_name}",
                        )
                    )
                    continue

                db_mod.update_scheduled_job(
                    paths.db_path,
                    job_id,
                    status="sending",
                    sending_started_at=ref_now.isoformat(),
                )

                try:
                    msg = BytesParser(policy=policy.default).parsebytes(eml_path.read_bytes())
                    dispatch_date = formatdate(timeval=ref_now.timestamp(), localtime=True)
                    if "Date" in msg:
                        del msg["Date"]
                    msg["Date"] = dispatch_date
                    from_email = str(job.get("from_email") or "")
                    to_addr = str(job.get("to") or "")
                    bcc_addrs = parse_email_list(job.get("bcc"), "bcc")
                    send_via_gmail_smtp(msg, from_email, app_password, bcc_addrs=bcc_addrs)
                except Exception as exc:
                    failed_job = db_mod.update_scheduled_job(
                        paths.db_path,
                        job_id,
                        status="failed",
                        error=str(exc),
                    )
                    try:
                        db_mod.insert_sent_message(
                            paths.db_path,
                            {
                                "contact_id": job.get("contact_id", ""),
                                "slug": job.get("slug", ""),
                                "scheduled_id": job_id,
                                "template": job.get("template", ""),
                                "from": job.get("from_email", ""),
                                "to": job.get("to", ""),
                                "bcc": job.get("bcc", []),
                                "subject": job.get("subject", ""),
                                "is_test": bool(job.get("is_test")),
                                "status": "error",
                                "error": str(exc),
                            },
                        )
                    except Exception:
                        pass
                    results.append(failed_job)
                    continue

                # SMTP succeeded: isolate post-send archival from delivery status
                archived_eml = ""
                archive_warning = ""
                try:
                    archived_eml = save_sent_eml(
                        msg,
                        archive_dir=paths.sent_dir,
                        slug=str(job.get("slug") or ""),
                        to_addr=str(job.get("to") or ""),
                        is_test=bool(job.get("is_test")),
                    )
                except Exception as exc:
                    archive_warning = f"Sent, but archiving .eml failed: {exc}"
                    sys.stderr.write(f"[perennote] WARNING: {archive_warning}\n")

                sent_at_iso = datetime.now(tz=timezone.utc).isoformat()
                sent_job = db_mod.update_scheduled_job(
                    paths.db_path,
                    job_id,
                    status="sent",
                    sent_at=sent_at_iso,
                    sent_eml_file=archived_eml,
                    error=archive_warning,
                )
                try:
                    db_mod.insert_sent_message(
                        paths.db_path,
                        {
                            "contact_id": job.get("contact_id", ""),
                            "slug": job.get("slug", ""),
                            "scheduled_id": job_id,
                            "template": job.get("template", ""),
                            "from": job.get("from_email", ""),
                            "to": job.get("to", ""),
                            "bcc": job.get("bcc", []),
                            "subject": job.get("subject", ""),
                            "is_test": bool(job.get("is_test")),
                            "status": "sent",
                            "eml_file": archived_eml,
                            "error": archive_warning,
                            "timestamp": sent_at_iso,
                        },
                    )
                except Exception as exc:
                    sys.stderr.write(f"[perennote] WARNING: failed to log sent row: {exc}\n")

                if not job.get("is_test") and job.get("contact_id"):
                    db_mod.mark_contact_outreach(
                        paths.db_path,
                        job["contact_id"],
                        decision="Sent",
                        sent_on=sent_at_iso[:10],
                    )
                results.append(sent_job)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    return results
