"""Strict URL validation, responsive multi-signature HTML/text rendering, and MIME assembly.

Leaves prototype ``perennote/mailer.py`` untouched while providing Perennote
v1.0.0 multi-signature cards, strict URL scheme validation (``https:``,
``http:``, ``mailto:``, ``tel:`` only), three photo layouts (``top_banner``,
``framed_inset``, ``bottom_keepsake``), ``omit_private_footer`` support for
Card-to-PNG rendering, browser-preview ``data:`` URI output, and RFC 5322
``multipart/alternative`` + ``multipart/related`` inline ``cid:`` ``.eml``
assembly via ``MediaStoreAdapter``.
"""

from __future__ import annotations

import base64
import html
import json
import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select

from . import config as cfg_mod
from . import mailer
from .db_session import WorkspaceScopedSession
from .media_store import BlobNotFoundError, MediaStoreAdapter
from .models import MediaAsset, Signer, SignerGroup, SignerGroupMember

ALLOWED_URL_SCHEMES: frozenset[str] = frozenset({"https", "http", "mailto", "tel"})
VALID_PHOTO_LAYOUTS: tuple[str, ...] = (
    "none",
    "top_banner",
    "framed_inset",
    "bottom_keepsake",
)

_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_PATTERN = re.compile(r"(?:\+?\d[\d\s().-]{6,}\d)")
_TEL_CHARS_RE = re.compile(r"^[0-9+\-().\s,;xX*#]+$")
_EMAIL_TARGET_RE = re.compile(r"^[^@\s<>\"']+@[^@\s<>\"']+\.[^@\s<>\"']+$")


class UnsafeUrlError(ValueError):
    """Raised when a signer or footer URL fails strict scheme or character validation."""


@dataclass(frozen=True)
class FooterLink:
    """Validated footer hyperlink entry."""

    label: str
    href: str
    underline: bool = False


@dataclass(frozen=True)
class SignerRenderData:
    """Signer metadata and optional signature image payload for card rendering."""

    id: str
    display_name: str
    signature_name: str = ""
    title: str = ""
    email: str = ""
    footer_lines: tuple[str, ...] = ()
    footer_links: tuple[dict[str, Any], ...] = ()
    signature_bytes: bytes | None = None
    signature_content_type: str = "image/png"


@dataclass(frozen=True)
class SignerGroupRenderData:
    """Ordered signer group configuration for multi-signature card rendering."""

    id: str
    name: str
    closing_default: str = "Warmly,"
    members: tuple[SignerRenderData, ...] = ()
    non_signing_names: tuple[str, ...] = ()
    footer_style: str = "personal"
    footer_name: str = ""
    footer_lines: tuple[str, ...] = ()
    footer_links: tuple[Any, ...] = ()
    style_notes_md: str = ""


@dataclass(frozen=True)
class PhotoRenderData:
    """Sanitized card photo derivative loaded from ``MediaStoreAdapter``."""

    id: str
    data: bytes
    content_type: str = "image/jpeg"
    width: int | None = None
    height: int | None = None
    alt_text: str = ""
    caption: str = ""
    filename: str = "card-photo.jpg"


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in value)


def validate_safe_url(
    raw_url: str,
    *,
    field_name: str = "url",
    allow_from_email_placeholder: bool = False,
) -> str:
    """Validate that ``raw_url`` uses only ``https:``, ``http:``, ``mailto:``, or ``tel:``.

    Rejects control characters (``\\x00``-``\\x1f``, ``\\x7f``, including embedded
    tabs and line breaks), protocol-relative URLs (``//...``), mixed-case or
    whitespace-obfuscated disallowed schemes (``javascript:``, ``data:``,
    ``vbscript:``, ``file:``), and empty-authority ``http:``/``https:`` URLs.
    """
    if not isinstance(raw_url, str):
        raise UnsafeUrlError(f"Invalid {field_name}: URL must be a string.")
    if _has_control_chars(raw_url):
        raise UnsafeUrlError(
            f"Invalid {field_name}: control characters, tabs, and line breaks are not allowed."
        )

    cleaned = raw_url.strip()
    if not cleaned:
        raise UnsafeUrlError(f"Invalid {field_name}: URL must not be empty.")
    if cleaned.startswith("//"):
        raise UnsafeUrlError(
            f"Invalid {field_name}: protocol-relative URLs ('//...') are not allowed."
        )

    # Reject internal whitespace before/within scheme or authority.
    colon_idx = cleaned.find(":")
    if colon_idx <= 0:
        raise UnsafeUrlError(
            f"Invalid {field_name}: explicit scheme required (https, http, mailto, or tel)."
        )
    raw_scheme = cleaned[:colon_idx]
    if any(ch.isspace() for ch in raw_scheme):
        raise UnsafeUrlError(f"Invalid {field_name}: whitespace in URL scheme is not allowed.")

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_URL_SCHEMES:
        raise UnsafeUrlError(
            f"Invalid {field_name}: disallowed URL scheme {scheme!r}; "
            "allowed schemes are https, http, mailto, and tel."
        )

    if scheme in ("http", "https"):
        if any(ch.isspace() for ch in cleaned):
            raise UnsafeUrlError(f"Invalid {field_name}: whitespace is not allowed in {scheme}: URLs.")
        if not cleaned[colon_idx + 1 :].startswith("//"):
            raise UnsafeUrlError(
                f"Invalid {field_name}: {scheme}: URL must include '//' and a host authority."
            )
        if not parsed.netloc or not parsed.hostname:
            raise UnsafeUrlError(
                f"Invalid {field_name}: {scheme}: URL must include a non-empty host authority."
            )
        return cleaned

    if scheme == "mailto":
        if any(ch.isspace() for ch in cleaned):
            raise UnsafeUrlError(f"Invalid {field_name}: whitespace is not allowed in mailto: URLs.")
        target = parsed.path.strip()
        if not target:
            raise UnsafeUrlError(f"Invalid {field_name}: mailto: URL requires a recipient address.")
        if allow_from_email_placeholder and target == "{from_email}":
            return cleaned
        # Allow comma-separated valid addresses in mailto: paths.
        parts = [p.strip() for p in target.split(",")]
        if not parts or any(not _EMAIL_TARGET_RE.match(p) for p in parts):
            raise UnsafeUrlError(f"Invalid {field_name}: malformed mailto: address {target!r}.")
        return cleaned

    # scheme == "tel"
    tel_target = parsed.path.strip()
    if not tel_target or not re.search(r"\d", tel_target) or not _TEL_CHARS_RE.match(tel_target):
        raise UnsafeUrlError(f"Invalid {field_name}: malformed tel: number {tel_target!r}.")
    return cleaned


def validate_footer_links(
    links: Any,
    *,
    field_name: str = "footer_links",
    from_email: str | None = None,
    allow_from_email_placeholder: bool = False,
) -> list[Any]:
    """Validate flat or row-grouped footer link lists fail-closed using ``validate_safe_url``."""
    if links is None:
        return []
    if not isinstance(links, list):
        raise UnsafeUrlError(f"Invalid {field_name}: expected a list of link objects.")
    if not links:
        return []

    def _validate_item(item: Any, idx_label: str) -> dict[str, Any]:
        if not isinstance(item, dict):
            raise UnsafeUrlError(f"Invalid {idx_label}: expected a link object with label and href.")
        raw_label = str(item.get("label") or "")
        raw_href = str(item.get("href") or "")
        if from_email is not None:
            raw_label = raw_label.replace("{from_email}", from_email)
            raw_href = raw_href.replace("{from_email}", from_email)
        clean_href = validate_safe_url(
            raw_href,
            field_name=f"{idx_label}.href",
            allow_from_email_placeholder=allow_from_email_placeholder,
        )
        clean_label = raw_label.replace("\r", "").replace("\n", "").strip() or clean_href
        return {
            "label": clean_label,
            "href": clean_href,
            "underline": bool(item.get("underline", False)),
        }

    if isinstance(links[0], list):
        validated_rows: list[list[dict[str, Any]]] = []
        for r_idx, row in enumerate(links):
            if not isinstance(row, list):
                raise UnsafeUrlError(f"Invalid {field_name}[{r_idx}]: expected a row list of links.")
            validated_rows.append(
                [_validate_item(it, f"{field_name}[{r_idx}][{c_idx}]") for c_idx, it in enumerate(row)]
            )
        return validated_rows

    return [_validate_item(it, f"{field_name}[{idx}]") for idx, it in enumerate(links)]


def validate_photo_layout(layout: str | None) -> str:
    """Validate and normalize ``photo_layout``."""
    clean = str(layout or "none").strip().lower() or "none"
    if clean not in VALID_PHOTO_LAYOUTS:
        raise ValueError(
            f"Invalid photo_layout {layout!r}; expected one of: {', '.join(VALID_PHOTO_LAYOUTS)}."
        )
    return clean


def data_uri_for_bytes(data: bytes, content_type: str) -> str:
    """Encode raw image bytes as a base64 ``data:`` URI for sandboxed browser preview."""
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{content_type};base64,{b64}"


def _parse_json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def load_signer_group_render_data(
    session: WorkspaceScopedSession,
    signer_group_id: str,
    media_store: MediaStoreAdapter,
) -> SignerGroupRenderData | None:
    """Load a workspace-scoped ``SignerGroup`` with ordered members and signature blobs."""
    group = session.scalars(select(SignerGroup).where(SignerGroup.id == signer_group_id)).first()
    if group is None:
        return None

    member_rows = list(
        session.scalars(
            select(SignerGroupMember)
            .where(SignerGroupMember.signer_group_id == group.id)
            .order_by(SignerGroupMember.position.asc(), SignerGroupMember.id.asc())
        ).all()
    )
    signer_ids = [m.signer_id for m in member_rows]
    signers_by_id: dict[str, Signer] = (
        {
            s.id: s
            for s in session.scalars(select(Signer).where(Signer.id.in_(signer_ids))).all()
        }
        if signer_ids
        else {}
    )
    asset_ids = [
        s.signature_media_asset_id
        for s in signers_by_id.values()
        if s.signature_media_asset_id
    ]
    assets_by_id: dict[str, MediaAsset] = (
        {
            a.id: a
            for a in session.scalars(select(MediaAsset).where(MediaAsset.id.in_(asset_ids))).all()
        }
        if asset_ids
        else {}
    )

    rendered_members: list[SignerRenderData] = []
    for mrow in member_rows:
        signer = signers_by_id.get(mrow.signer_id)
        if signer is None:
            continue
        sig_bytes: bytes | None = None
        sig_ctype = "image/png"
        if signer.signature_media_asset_id:
            asset = assets_by_id.get(signer.signature_media_asset_id)
            if asset is not None and asset.blob_key:
                try:
                    sig_bytes = media_store.get_blob(session.workspace_id, asset.blob_key)
                    sig_ctype = asset.content_type or "image/png"
                except BlobNotFoundError:
                    sig_bytes = None
        rendered_members.append(
            SignerRenderData(
                id=signer.id,
                display_name=signer.display_name,
                signature_name=signer.signature_name,
                title=signer.title,
                email=signer.email,
                footer_lines=tuple(
                    str(x).strip()
                    for x in _parse_json_list(signer.footer_lines_json)
                    if str(x).strip()
                ),
                footer_links=tuple(_parse_json_list(signer.footer_links_json)),
                signature_bytes=sig_bytes,
                signature_content_type=sig_ctype,
            )
        )

    return SignerGroupRenderData(
        id=group.id,
        name=group.name,
        closing_default=group.closing_default or "Warmly,",
        members=tuple(rendered_members),
        non_signing_names=tuple(
            str(n).strip()
            for n in _parse_json_list(group.non_signing_names_json)
            if str(n).strip()
        ),
        footer_style=group.footer_style or "personal",
        footer_name=group.footer_name or "",
        footer_lines=tuple(
            str(x).strip() for x in _parse_json_list(group.footer_lines_json) if str(x).strip()
        ),
        footer_links=tuple(_parse_json_list(group.footer_links_json)),
        style_notes_md=group.style_notes_md or "",
    )


def load_photo_render_data(
    session: WorkspaceScopedSession,
    media_asset_id: str,
    media_store: MediaStoreAdapter,
    *,
    caption_override: str | None = None,
) -> PhotoRenderData | None:
    """Load a workspace-scoped card photo ``MediaAsset`` and its sanitized blob bytes."""
    asset = session.scalars(select(MediaAsset).where(MediaAsset.id == media_asset_id)).first()
    if asset is None or not asset.blob_key:
        return None
    blob_bytes = media_store.get_blob(session.workspace_id, asset.blob_key)
    ext = ".jpg" if "jpeg" in (asset.content_type or "").lower() else ".png"
    caption = caption_override if caption_override is not None else (asset.caption or "")
    return PhotoRenderData(
        id=asset.id,
        data=blob_bytes,
        content_type=asset.content_type or "image/jpeg",
        width=asset.width,
        height=asset.height,
        alt_text=asset.alt_text or caption or "Card photo",
        caption=caption,
        filename=f"photo-{asset.id[:12]}{ext}",
    )


def _is_private_footer_line(line: str) -> bool:
    return bool(_EMAIL_PATTERN.search(line) or _PHONE_PATTERN.search(line))


def _is_private_footer_link(item: dict[str, Any]) -> bool:
    href = str(item.get("href") or "").strip().lower()
    label = str(item.get("label") or "").strip()
    if href.startswith("mailto:") or href.startswith("tel:"):
        return True
    if _EMAIL_PATTERN.search(label) or _PHONE_PATTERN.search(label):
        return True
    return False


def _resolve_effective_footer_spec(
    note: dict[str, Any],
    profile: dict[str, Any],
    signer_group: SignerGroupRenderData | None,
    *,
    from_email: str,
    omit_private_footer: bool,
) -> dict[str, Any] | None:
    """Build and fail-closed validate the footer spec from signer group or workspace profile."""
    footer_key = str(
        note.get("footer_style")
        or (signer_group.footer_style if signer_group is not None else "")
        or profile.get("default_footer")
        or "personal"
    ).strip().lower()
    if footer_key == "none":
        return None

    spec: dict[str, Any] | None = None
    if signer_group is not None:
        has_group_footer = bool(
            signer_group.footer_name.strip()
            or signer_group.footer_lines
            or signer_group.footer_links
        )
        if has_group_footer:
            spec = {
                "name": signer_group.footer_name.strip(),
                "lines": list(signer_group.footer_lines),
                "links": list(signer_group.footer_links),
            }
        else:
            # Synthesize from individual member footer metadata when group footer is blank.
            member_lines: list[str] = []
            member_links: list[dict[str, Any]] = []
            for m in signer_group.members:
                for line in m.footer_lines:
                    if line not in member_lines:
                        member_lines.append(line)
                for lk in m.footer_links:
                    if isinstance(lk, dict):
                        member_links.append(lk)
            if member_lines or member_links:
                spec = {
                    "name": signer_group.name,
                    "lines": member_lines,
                    "links": member_links,
                }

    if spec is None:
        footers = profile.get("footers") or {}
        raw_profile_spec = footers.get(footer_key)
        if isinstance(raw_profile_spec, dict):
            spec = {
                "name": str(raw_profile_spec.get("name") or "").strip(),
                "lines": [
                    str(x).strip()
                    for x in (raw_profile_spec.get("lines") or [])
                    if str(x).strip()
                ],
                "links": list(raw_profile_spec.get("links") or []),
            }

    if not spec:
        return None

    # Validate ALL links fail-closed BEFORE rendering (even if omit_private_footer filters some).
    validated_links = validate_footer_links(
        spec.get("links") or [],
        field_name="footer.links",
        from_email=from_email,
        allow_from_email_placeholder=False,
    )
    lines = [str(line).strip() for line in (spec.get("lines") or []) if str(line).strip()]
    name = str(spec.get("name") or "").strip()

    if omit_private_footer:
        lines = [ln for ln in lines if not _is_private_footer_line(ln)]
        if validated_links and isinstance(validated_links[0], list):
            filtered_rows: list[list[dict[str, Any]]] = []
            for row in validated_links:
                kept = [lk for lk in row if not _is_private_footer_link(lk)]
                if kept:
                    filtered_rows.append(kept)
            validated_links = filtered_rows
        else:
            validated_links = [lk for lk in validated_links if not _is_private_footer_link(lk)]
        # Omit the footer block if nothing non-private remains (no dangling divider with only a name).
        if not lines and not validated_links:
            return None

    if not name and not lines and not validated_links:
        return None
    return {"name": name, "lines": lines, "links": validated_links}


def _render_paragraph_html(text: str, bottom_px: int) -> str:
    lines = [html.escape(line) for line in text.strip().splitlines()]
    inner = "<br>".join(lines)
    return f'<p style="margin:0 0 {bottom_px}px;padding:0;overflow-wrap:break-word;">{inner}</p>'


def _render_safe_footer_html(footer_spec: dict[str, Any] | None, footer_rule: str) -> str:
    if not footer_spec:
        return ""
    name = html.escape(str(footer_spec.get("name") or "").strip())
    lines = [
        html.escape(str(line).strip())
        for line in (footer_spec.get("lines") or [])
        if str(line).strip()
    ]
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
        link_rows: list[list[dict[str, Any]]] = links if isinstance(links[0], list) else [links]
        rendered_rows: list[str] = []
        for row in link_rows:
            anchors: list[str] = []
            for item in row:
                # Re-validate fail-closed immediately before HTML emission.
                safe_href = validate_safe_url(str(item.get("href") or ""), field_name="footer.href")
                label_esc = html.escape(str(item.get("label") or safe_href))
                href_esc = html.escape(safe_href, quote=True)
                deco = "underline" if item.get("underline") else "none"
                anchors.append(
                    f'<a class="footer-link" href="{href_esc}" '
                    f'style="color:#214f69;text-decoration:{deco};">{label_esc}</a>'
                )
            if anchors:
                rendered_rows.append(" &nbsp;&middot;&nbsp; ".join(anchors))
        if rendered_rows:
            blocks.append(
                f'<p style="margin:0;padding:0;overflow-wrap:break-word;">{"<br>\n".join(rendered_rows)}</p>'
            )

    return (
        f'\n<div class="card-footer" style="margin-top:17px;border-top:1px solid {footer_rule};padding-top:16px;'
        'font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.52;color:#40586a;">\n'
        + "\n".join(blocks)
        + "\n</div>"
    )


def _render_safe_footer_text(footer_spec: dict[str, Any] | None) -> str:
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
                safe_href = validate_safe_url(str(item.get("href") or ""), field_name="footer.href")
                label = str(item.get("label") or safe_href).strip()
                if safe_href.startswith("http://") or safe_href.startswith("https://"):
                    parts.append(f"{label} ({safe_href})")
                else:
                    parts.append(label)
            if parts:
                out_lines.append(" · ".join(parts))
    return "\n".join(out_lines)


def _render_photo_block_html(
    photo_src: str | None,
    photo_layout: str,
    *,
    alt_text: str,
    caption: str,
    rule_color: str,
    subtitle_color: str,
) -> str:
    if not photo_src or photo_layout == "none":
        return ""
    src_esc = html.escape(photo_src, quote=True)
    alt_esc = html.escape(alt_text or caption or "Card photo", quote=True)
    cap_clean = caption.strip()
    cap_html = (
        f'<p class="photo-caption" style="margin:8px 0 0;padding:0;'
        f'font-family:Georgia,\'Times New Roman\',serif;font-style:italic;'
        f'font-size:14px;line-height:1.45;color:{subtitle_color};text-align:center;'
        f'overflow-wrap:break-word;">{html.escape(cap_clean)}</p>'
        if cap_clean
        else ""
    )

    if photo_layout == "top_banner":
        return (
            '<div class="photo-block photo-top-banner" data-photo-layout="top_banner" '
            'style="margin:0 0 18px;padding:0;text-align:center;">'
            f'<img class="card-photo-img" src="{src_esc}" alt="{alt_esc}" border="0" '
            'style="display:block;width:100%;max-width:100%;height:auto;border:0;outline:none;'
            'text-decoration:none;border-radius:3px;">'
            f"{cap_html}</div>"
        )

    if photo_layout == "framed_inset":
        return (
            '<div class="photo-block photo-framed-inset" data-photo-layout="framed_inset" '
            f'style="margin:0 0 20px;padding:8px;border:1px solid {rule_color};'
            'background-color:#ffffff;border-radius:3px;text-align:center;">'
            f'<img class="card-photo-img" src="{src_esc}" alt="{alt_esc}" border="0" '
            'style="display:block;margin:0 auto;width:100%;max-width:100%;height:auto;border:0;'
            'outline:none;text-decoration:none;">'
            f"{cap_html}</div>"
        )

    # bottom_keepsake
    return (
        '<div class="photo-block photo-bottom-keepsake" data-photo-layout="bottom_keepsake" '
        f'style="margin:18px 0 6px;padding:10px;border:1px solid {rule_color};'
        'background-color:#ffffff;border-radius:3px;text-align:center;">'
        f'<img class="card-photo-img" src="{src_esc}" alt="{alt_esc}" border="0" '
        'style="display:block;margin:0 auto;width:100%;max-width:100%;height:auto;border:0;'
        'outline:none;text-decoration:none;">'
        f"{cap_html}</div>"
    )


def _render_signatures_html(
    signer_group: SignerGroupRenderData | None,
    *,
    include_signature_image: bool,
    signer_img_srcs: dict[str, str],
    fallback_sig_name: str,
    fallback_img_src: str | None,
    body_color: str,
) -> str:
    """Render 0, 1, 2 (side-by-side <=600px, stacked <=480px), or >2 (2-col rows) signatures."""
    parts: list[str] = []

    if signer_group is None:
        if include_signature_image and fallback_img_src:
            parts.append(
                '\n<p style="margin:9px 0 0;padding:0 0 0 18px;line-height:1;">'
                f'<img class="sig-img" src="{html.escape(fallback_img_src, quote=True)}" '
                f'alt="{html.escape(fallback_sig_name, quote=True)}" border="0" '
                'style="display:block;border:0;outline:none;text-decoration:none;'
                'max-width:180px;width:auto;max-height:67px;height:auto;">'
                "</p>"
            )
        else:
            parts.append(
                f'\n<p style="margin:8px 0 0;padding:0;color:{body_color};">'
                f"{html.escape(fallback_sig_name)}</p>"
            )
        return "".join(parts)

    members = signer_group.members
    if not members:
        if signer_group.non_signing_names:
            names_text = ", ".join(signer_group.non_signing_names)
            parts.append(
                f'\n<p class="non-signing-names" style="margin:8px 0 0;padding:0;color:{body_color};">'
                f"{html.escape(names_text)}</p>"
            )
        else:
            parts.append(
                f'\n<p style="margin:8px 0 0;padding:0;color:{body_color};">'
                f"{html.escape(signer_group.name or fallback_sig_name)}</p>"
            )
        return "".join(parts)

    # Render ordered members in a fixed-width email-safe table (1 col for 1 signer, 2-col rows for >=2).
    rows_html: list[str] = []
    if len(members) == 1:
        m = members[0]
        src = signer_img_srcs.get(m.id) if include_signature_image else None
        rows_html.append(
            "<tr>"
            + _render_single_signer_cell(
                m,
                img_src=src,
                width_pct="100%",
                padding_right="0",
                index=0,
                body_color=body_color,
            )
            + "</tr>"
        )
    else:
        for row_start in range(0, len(members), 2):
            pair = members[row_start : row_start + 2]
            cells: list[str] = []
            for offset, m in enumerate(pair):
                src = signer_img_srcs.get(m.id) if include_signature_image else None
                pad_right = "16px" if offset == 0 and len(pair) == 2 else "0"
                cells.append(
                    _render_single_signer_cell(
                        m,
                        img_src=src,
                        width_pct="50%",
                        padding_right=pad_right,
                        index=row_start + offset,
                        body_color=body_color,
                    )
                )
            if len(pair) == 1:
                cells.append('<td class="sig-cell-spacer" width="50%" style="width:50%;"></td>')
            rows_html.append("<tr>\n" + "\n".join(cells) + "\n</tr>")

    parts.append(
        '\n<table class="sig-table" role="presentation" cellpadding="0" cellspacing="0" border="0" '
        'width="100%" style="width:100%;max-width:540px;border-collapse:collapse;margin:10px 0 4px;">\n'
        + "\n".join(rows_html)
        + "\n</table>"
    )

    if signer_group.non_signing_names:
        joined = ", ".join(signer_group.non_signing_names)
        parts.append(
            '\n<p class="non-signing-names" style="margin:4px 0 0;padding:0;'
            f'font-family:Georgia,\'Times New Roman\',serif;font-size:16px;color:{body_color};'
            f'overflow-wrap:break-word;">&amp; {html.escape(joined)}</p>'
        )

    return "".join(parts)


def _render_single_signer_cell(
    signer: SignerRenderData,
    *,
    img_src: str | None,
    width_pct: str,
    padding_right: str,
    index: int,
    body_color: str,
) -> str:
    label_name = signer.signature_name.strip() or signer.display_name.strip()
    name_esc = html.escape(label_name)
    title_esc = html.escape(signer.title.strip()) if signer.title.strip() else ""

    inner_parts: list[str] = []
    if img_src:
        inner_parts.append(
            f'<img class="sig-img" src="{html.escape(img_src, quote=True)}" '
            f'alt="{html.escape(label_name, quote=True)} signature" border="0" '
            'style="display:block;border:0;outline:none;text-decoration:none;'
            'max-width:180px;width:auto;max-height:70px;height:auto;margin:0 0 6px;">'
        )
    inner_parts.append(
        f'<div class="sig-name" style="font-family:Georgia,\'Times New Roman\',serif;'
        f'font-size:17px;line-height:1.35;color:{body_color};overflow-wrap:break-word;">'
        f"{name_esc}</div>"
    )
    if title_esc:
        inner_parts.append(
            '<div class="sig-title" style="font-family:Arial,Helvetica,sans-serif;'
            'font-size:13px;line-height:1.35;color:#4f6270;margin-top:2px;'
            f'overflow-wrap:break-word;">{title_esc}</div>'
        )

    return (
        f'<td class="sig-cell" data-signer-index="{index}" width="{width_pct}" valign="bottom" '
        f'style="width:{width_pct};vertical-align:bottom;padding:0 {padding_right} 10px 0;'
        'box-sizing:border-box;">'
        + "".join(inner_parts)
        + "</td>"
    )


def build_card_html(
    note: dict[str, Any],
    template: dict[str, Any],
    profile: dict[str, Any],
    *,
    signer_group: SignerGroupRenderData | None = None,
    signer_img_srcs: dict[str, str] | None = None,
    fallback_img_src: str | None = None,
    photo_src: str | None = None,
    photo_layout: str = "none",
    photo_caption: str = "",
    photo_alt: str = "",
    paper_bg_src: str | None = None,
    emblem_src: str | None = None,
    from_email: str | None = None,
    omit_private_footer: bool = False,
) -> str:
    """Render an email-safe responsive HTML card with multi-signature and photo layout support."""
    clean_layout = validate_photo_layout(photo_layout)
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
    fallback_sig_name = str(profile.get("signature_name") or profile.get("from_name") or "Sender")

    # Fail-closed validate footer URLs before rendering anything.
    footer_spec = _resolve_effective_footer_spec(
        note,
        profile,
        signer_group,
        from_email=effective_from,
        omit_private_footer=omit_private_footer,
    )

    title_text = note.get("title") or template.get("default_title", "Warm Regards")
    subtitle_raw = (
        note.get("subtitle")
        if note.get("subtitle") is not None
        else template.get("default_subtitle", "")
    )
    title = html.escape(str(title_text))
    subtitle = re.sub(
        r"([A-Z][a-z]+) (\d{4})",
        r"\1&nbsp;\2",
        html.escape(str(subtitle_raw)).replace(" · ", " &nbsp;&middot;&nbsp; "),
    )

    photo_html = _render_photo_block_html(
        photo_src,
        clean_layout,
        alt_text=photo_alt,
        caption=photo_caption,
        rule_color=rule_color,
        subtitle_color=subtitle_color,
    )
    top_banner_html = photo_html if clean_layout == "top_banner" else ""
    framed_inset_html = photo_html if clean_layout == "framed_inset" else ""
    bottom_keepsake_html = photo_html if clean_layout == "bottom_keepsake" else ""

    body_blocks: list[str] = []
    salutation = str(note.get("salutation") or "").strip()
    if salutation:
        body_blocks.append(_render_paragraph_html(salutation, 16))

    paragraphs = [str(p).strip() for p in note.get("paragraphs", []) if str(p).strip()]
    for idx, para in enumerate(paragraphs):
        spacing = 21 if idx == len(paragraphs) - 1 else 16
        body_blocks.append(_render_paragraph_html(para, spacing))

    closing = str(note.get("closing") or "").strip()
    if not closing and signer_group is not None:
        closing = signer_group.closing_default.strip()
    if closing:
        body_blocks.append(_render_paragraph_html(closing, 5))

    letter_html = "\n".join(body_blocks)
    subject_escaped = html.escape(
        str(note.get("subject") or template.get("default_subject", "Greetings"))
    )

    sig_html = _render_signatures_html(
        signer_group,
        include_signature_image=bool(note.get("include_signature_image", True)),
        signer_img_srcs=signer_img_srcs or {},
        fallback_sig_name=fallback_sig_name,
        fallback_img_src=fallback_img_src,
        body_color=body_color,
    )

    footer_html = _render_safe_footer_html(footer_spec, footer_rule)

    if str(subtitle_raw).strip():
        subtitle_row = (
            f'<tr>\n<td colspan="3" align="center" style="font-family:Georgia,\'Times New Roman\',serif;'
            f'font-size:15px;line-height:1.5;text-align:center;color:{subtitle_color};padding-bottom:25px;">'
            f"{subtitle}</td>\n</tr>"
        )
    else:
        subtitle_row = '<tr><td colspan="3" style="padding-bottom:18px;"></td></tr>'

    paper_attr = f' background="{html.escape(paper_bg_src, quote=True)}"' if paper_bg_src else ""
    paper_css = (
        f"background-color:{card_bg};background-image:url('{paper_bg_src}');"
        "background-repeat:repeat;background-size:160px 160px;"
        if paper_bg_src
        else f"background-color:{card_bg};"
    )

    if emblem_src:
        ew = int(style.get("emblem_width", 168))
        eh = int(style.get("emblem_height", 73))
        ealt = html.escape(str(style.get("emblem_alt", "")), quote=True)
        ornament_row = (
            "<tr>\n"
            '<td colspan="3" align="center" style="text-align:center;padding:0 0 4px;">'
            f'<img src="{html.escape(emblem_src, quote=True)}" alt="{ealt}" width="{ew}" height="{eh}" border="0" '
            f'style="display:block;margin:0 auto;border:0;outline:none;text-decoration:none;width:{ew}px;height:{eh}px;max-width:100%;height:auto;">'
            "</td>\n</tr>"
        )
    else:
        ornament_row = (
            "<tr>\n"
            f'<td width="30%" style="vertical-align:middle;width:30%;"><div style="border-top:1px solid {rule_color};line-height:1px;font-size:1px;">&nbsp;</div></td>\n'
            f'<td width="40%" align="center" style="text-align:center;padding:0 4px;font-family:\'Segoe UI Symbol\',\'Apple Symbols\',\'DejaVu Sans\',sans-serif;font-size:16px;line-height:1.2;color:{ornament_center_color};"><span style="color:{ornament_side_color};">{ornament_side}</span>&nbsp;<span style="font-size:26px;vertical-align:middle;">{ornament_center}</span>&nbsp;<span style="color:{ornament_side_color};">{ornament_side}</span></td>\n'
            f'<td width="30%" style="vertical-align:middle;width:30%;"><div style="border-top:1px solid {rule_color};line-height:1px;font-size:1px;">&nbsp;</div></td>\n'
            "</tr>"
        )

    inner_content = f"""{top_banner_html}
<table role="presentation" cellspacing="0" cellpadding="0" border="0" width="100%" style="width:100%;border-collapse:collapse;">
{ornament_row}
<tr>
<td colspan="3" align="center" style="font-family:Georgia,'Times New Roman',serif;font-style:{title_font_style};font-size:32px;line-height:1.2;color:{title_color};text-align:center;padding:6px 0 5px;overflow-wrap:break-word;">{title}</td>
</tr>
{subtitle_row}
</table>
{framed_inset_html}
{letter_html}{sig_html}{bottom_keepsake_html}{footer_html}"""

    if inner_frame:
        card_body = (
            f'<td class="frame-outer" bgcolor="{card_bg}"{paper_attr} style="padding:16px;{paper_css}">\n'
            f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="width:100%;border-collapse:collapse;border:1px solid {inner_frame};">\n'
            "<tr>\n"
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
* {{ box-sizing: border-box; }}
@media only screen and (max-width: 480px) {{
  .outer-cell {{ padding: 12px 8px !important; }}
  .frame-outer {{ padding: 10px !important; }}
  .card-pad {{ padding: 20px 16px 22px 16px !important; }}
  .sig-table {{ display: block !important; width: 100% !important; max-width: 100% !important; }}
  .sig-table tbody {{ display: block !important; width: 100% !important; }}
  .sig-table tr {{ display: block !important; width: 100% !important; }}
  .sig-cell {{ display: block !important; width: 100% !important; max-width: 100% !important; padding: 0 0 14px 0 !important; }}
  .sig-cell-spacer {{ display: none !important; }}
  .sig-img, .card-photo-img {{ max-width: 100% !important; height: auto !important; }}
  .footer-link {{ white-space: normal !important; overflow-wrap: anywhere !important; }}
}}
</style>
</head>
<body style="margin:0;padding:0;background-color:{outer_bg};-webkit-text-size-adjust:100%;-ms-text-size-adjust:100%;">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" bgcolor="{outer_bg}" style="width:100%;background-color:{outer_bg};border-collapse:collapse;">
<tr>
<td class="outer-cell" align="center" style="padding:28px 12px;">
<!--[if mso]>
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="600" align="center" style="width:600px;">
<tr><td>
<![endif]-->
<table class="card-shell" role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" bgcolor="{card_bg}"{paper_attr} style="width:100%;max-width:600px;{paper_css}border-collapse:collapse;border-top:3px solid {top_border};border-bottom:1px solid {bottom_border};border-left:1px solid #e4dccb;border-right:1px solid #e4dccb;box-shadow:0 6px 24px rgba(24,42,54,0.08);">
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
    signer_group: SignerGroupRenderData | None = None,
    photo_layout: str = "none",
    photo_caption: str = "",
    from_email: str | None = None,
    omit_private_footer: bool = False,
) -> str:
    """Render the plain-text alternative for a multi-signature and optional photo card."""
    clean_layout = validate_photo_layout(photo_layout)
    effective_from = (from_email or "").strip() or str(profile.get("from_email") or "you@example.com")
    fallback_sig_name = str(profile.get("signature_name") or profile.get("from_name") or "Sender")

    footer_spec = _resolve_effective_footer_spec(
        note,
        profile,
        signer_group,
        from_email=effective_from,
        omit_private_footer=omit_private_footer,
    )

    parts: list[str] = []
    cap_clean = photo_caption.strip()
    if clean_layout in ("top_banner", "framed_inset") and cap_clean:
        parts.append(f"[Photo: {cap_clean}]")

    salutation = str(note.get("salutation") or "").strip()
    if salutation:
        parts.append(salutation)
    for para in note.get("paragraphs", []):
        if str(para).strip():
            parts.append(str(para).strip())

    closing = str(note.get("closing") or "").strip()
    if not closing and signer_group is not None:
        closing = signer_group.closing_default.strip()

    sig_lines: list[str] = []
    if closing:
        sig_lines.append(closing)
    if signer_group is not None:
        if signer_group.members:
            names = [m.signature_name.strip() or m.display_name.strip() for m in signer_group.members]
            sig_lines.append(" & ".join(names) if len(names) == 2 else ", ".join(names))
        elif signer_group.name:
            sig_lines.append(signer_group.name)
        if signer_group.non_signing_names:
            sig_lines.append("& " + ", ".join(signer_group.non_signing_names))
    else:
        sig_lines.append(fallback_sig_name)
    parts.append("\n".join(sig_lines))

    if clean_layout == "bottom_keepsake" and cap_clean:
        parts.append(f"[Photo: {cap_clean}]")

    footer_text = _render_safe_footer_text(footer_spec)
    if footer_text:
        parts.append(footer_text)
    return "\n\n".join(parts) + "\n"


def render_card_preview(
    note: dict[str, Any],
    template: dict[str, Any],
    profile: dict[str, Any],
    *,
    signer_group: SignerGroupRenderData | None = None,
    photo: PhotoRenderData | None = None,
    photo_layout: str = "none",
    photo_caption: str = "",
    from_email: str | None = None,
    assets_dir: Path = cfg_mod.ASSETS_DIR,
    omit_private_footer: bool = False,
) -> dict[str, str]:
    """Render HTML and plain-text card preview using inline ``data:`` URIs for sandboxed iframes."""
    clean_layout = validate_photo_layout(photo_layout)
    effective_caption = photo_caption if photo_caption.strip() else (photo.caption if photo else "")
    effective_alt = photo.alt_text if photo else effective_caption

    signer_img_srcs: dict[str, str] = {}
    if signer_group is not None and note.get("include_signature_image", True):
        for member in signer_group.members:
            if member.signature_bytes:
                signer_img_srcs[member.id] = data_uri_for_bytes(
                    member.signature_bytes,
                    member.signature_content_type or "image/png",
                )

    photo_src: str | None = None
    if photo is not None and clean_layout != "none":
        photo_src = data_uri_for_bytes(photo.data, photo.content_type)

    linen_path = assets_dir / "linen.png"
    linen_uri = mailer.png_data_uri(linen_path) if linen_path.is_file() else None
    emblem_name = template.get("style", {}).get("emblem_png")
    emblem_path = mailer.resolve_emblem_path(emblem_name, assets_dir)
    emblem_uri = mailer.png_data_uri(emblem_path) if emblem_path else None

    rendered_html = build_card_html(
        note,
        template,
        profile,
        signer_group=signer_group,
        signer_img_srcs=signer_img_srcs,
        fallback_img_src=None,
        photo_src=photo_src,
        photo_layout=clean_layout,
        photo_caption=effective_caption,
        photo_alt=effective_alt,
        paper_bg_src=linen_uri,
        emblem_src=emblem_uri,
        from_email=from_email,
        omit_private_footer=omit_private_footer,
    )
    rendered_text = build_plain_text(
        note,
        profile,
        signer_group=signer_group,
        photo_layout=clean_layout,
        photo_caption=effective_caption,
        from_email=from_email,
        omit_private_footer=omit_private_footer,
    )
    return {"html": rendered_html, "text": rendered_text}


def build_card_message(
    note: dict[str, Any],
    template: dict[str, Any],
    profile: dict[str, Any],
    *,
    to_addrs: str | list[str],
    from_email: str | None = None,
    from_name: str | None = None,
    signer_group: SignerGroupRenderData | None = None,
    photo: PhotoRenderData | None = None,
    photo_layout: str = "none",
    photo_caption: str = "",
    fallback_signature_png: Path | None = None,
    linen_png: Path | None = None,
    assets_dir: Path = cfg_mod.ASSETS_DIR,
    subject_override: str | None = None,
    omit_private_footer: bool = False,
) -> EmailMessage:
    """Assemble an RFC 5322 ``EmailMessage`` with inline ``cid:`` signatures, photo, linen, and emblem."""
    clean_layout = validate_photo_layout(photo_layout)
    clean_from_email = mailer.validate_email_address(
        from_email or str(profile.get("from_email") or ""),
        "from_email",
    )
    clean_from_name = mailer.sanitize_header(
        from_name or str(profile.get("from_name") or ""),
        "from_name",
    )
    recipient_list = mailer.parse_email_list(to_addrs, "to")
    if not recipient_list:
        raise ValueError("At least one valid recipient email address is required.")
    formatted_recipients = [mailer.format_recipient_header(addr, "to") for addr in recipient_list]

    subject = mailer.sanitize_header(
        subject_override or note.get("subject") or template.get("default_subject", "Greetings"),
        "subject",
    )

    msg = EmailMessage()
    msg["From"] = formataddr((clean_from_name, clean_from_email))
    msg["To"] = ", ".join(formatted_recipients)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    domain = clean_from_email.split("@", 1)[1]
    msg["Message-ID"] = make_msgid(domain=domain)

    effective_caption = photo_caption if photo_caption.strip() else (photo.caption if photo else "")
    effective_alt = photo.alt_text if photo else effective_caption

    plain_text = build_plain_text(
        note,
        profile,
        signer_group=signer_group,
        photo_layout=clean_layout,
        photo_caption=effective_caption,
        from_email=clean_from_email,
        omit_private_footer=omit_private_footer,
    )
    msg.set_content(plain_text, charset="utf-8")

    # Prepare inline cid: attachments
    related_parts: list[tuple[bytes, str, str, str, str]] = []  # (data, maintype, subtype, cid, filename)
    signer_img_srcs: dict[str, str] = {}
    fallback_sig_cid: str | None = None

    if bool(note.get("include_signature_image", True)):
        if signer_group is not None:
            for idx, member in enumerate(signer_group.members):
                if member.signature_bytes:
                    cid = make_msgid(domain=domain)
                    ctype = member.signature_content_type or "image/png"
                    maintype, _, subtype = ctype.partition("/")
                    maintype = maintype or "image"
                    subtype = subtype or "png"
                    ext = "png" if subtype == "png" else "jpg"
                    signer_img_srcs[member.id] = f"cid:{cid[1:-1]}"
                    related_parts.append(
                        (
                            member.signature_bytes,
                            maintype,
                            subtype,
                            cid,
                            f"signature-{idx + 1}.{ext}",
                        )
                    )
        elif fallback_signature_png is not None and fallback_signature_png.is_file():
            fallback_sig_cid = make_msgid(domain=domain)
            related_parts.append(
                (
                    fallback_signature_png.read_bytes(),
                    "image",
                    "png",
                    fallback_sig_cid,
                    "signature.png",
                )
            )

    photo_cid: str | None = None
    if photo is not None and clean_layout != "none":
        photo_cid = make_msgid(domain=domain)
        ctype = photo.content_type or "image/jpeg"
        maintype, _, subtype = ctype.partition("/")
        maintype = maintype or "image"
        subtype = subtype or "jpeg"
        related_parts.append(
            (
                photo.data,
                maintype,
                subtype,
                photo_cid,
                photo.filename or "card-photo.jpg",
            )
        )

    resolved_linen = linen_png if linen_png is not None else (assets_dir / "linen.png")
    linen_cid: str | None = None
    if resolved_linen and resolved_linen.is_file():
        linen_cid = make_msgid(domain=domain)
        related_parts.append(
            (
                resolved_linen.read_bytes(),
                "image",
                "png",
                linen_cid,
                "linen-paper.png",
            )
        )

    emblem_path = mailer.resolve_emblem_path(template.get("style", {}).get("emblem_png"), assets_dir)
    emblem_cid: str | None = None
    if emblem_path is not None:
        emblem_cid = make_msgid(domain=domain)
        related_parts.append(
            (
                emblem_path.read_bytes(),
                "image",
                "png",
                emblem_cid,
                emblem_path.name,
            )
        )

    html_body = build_card_html(
        note,
        template,
        profile,
        signer_group=signer_group,
        signer_img_srcs=signer_img_srcs,
        fallback_img_src=f"cid:{fallback_sig_cid[1:-1]}" if fallback_sig_cid else None,
        photo_src=f"cid:{photo_cid[1:-1]}" if photo_cid else None,
        photo_layout=clean_layout,
        photo_caption=effective_caption,
        photo_alt=effective_alt,
        paper_bg_src=f"cid:{linen_cid[1:-1]}" if linen_cid else None,
        emblem_src=f"cid:{emblem_cid[1:-1]}" if emblem_cid else None,
        from_email=clean_from_email,
        omit_private_footer=omit_private_footer,
    )
    msg.add_alternative(html_body, subtype="html", charset="utf-8")
    html_part = msg.get_payload()[1]

    for blob, maintype, subtype, cid, filename in related_parts:
        html_part.add_related(
            blob,
            maintype=maintype,
            subtype=subtype,
            cid=cid,
            filename=filename,
            disposition="inline",
        )

    return msg
