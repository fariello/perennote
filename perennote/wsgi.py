"""WSGI web application for Perennote (served directly by Apache mod_wsgi or wsgiref)."""

from __future__ import annotations

import json
import os
import smtplib
import sys
import tempfile
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, unquote, urlparse

from . import backup as backup_mod
from . import config as cfg_mod
from . import db as db_mod
from . import mailer
from . import xlsx_io

MAX_BODY_BYTES = 512 * 1024


class PerennoteState:
    def __init__(self, paths: cfg_mod.PerennotePaths | None = None) -> None:
        self.paths = paths or cfg_mod.PerennotePaths.from_data_dir()
        self.paths.ensure_dirs()
        db_mod.init_db(self.paths.db_path)
        self._linen_uri: str | None = None
        self._emblem_cache: dict[str, str] = {}

    def get_profile(self) -> dict[str, Any]:
        return cfg_mod.load_profile(self.paths)

    def get_signature_png(self, profile: dict[str, Any]) -> Path | None:
        return cfg_mod.resolve_signature_png(self.paths, profile)

    def get_signature_data_uri(self, profile: dict[str, Any]) -> str | None:
        sig = self.get_signature_png(profile)
        return mailer.png_data_uri(sig) if sig else None

    def get_linen_data_uri(self) -> str | None:
        linen = self.paths.assets_dir / "linen.png"
        if not linen.is_file():
            return None
        if self._linen_uri is None:
            self._linen_uri = mailer.png_data_uri(linen)
        return self._linen_uri

    def get_emblem_data_uri(self, template: dict[str, Any]) -> str | None:
        emblem_name = template.get("style", {}).get("emblem_png")
        if not emblem_name:
            return None
        if emblem_name not in self._emblem_cache:
            path = mailer.resolve_emblem_path(emblem_name, self.paths.assets_dir)
            if path:
                self._emblem_cache[emblem_name] = mailer.png_data_uri(path)
        return self._emblem_cache.get(emblem_name)

    def get_app_password(self) -> str:
        return mailer.get_configured_app_password(self.paths.smtp_env_path)


def _status_line(code: int) -> str:
    return f"{code} {HTTPStatus(code).phrase}"


def _build_response(
    start_response: Callable[..., Any],
    status: int,
    body: bytes,
    content_type: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> list[bytes]:
    headers: list[tuple[str, str]] = [
        ("X-Content-Type-Options", "nosniff"),
        ("Referrer-Policy", "no-referrer"),
    ]
    if content_type is not None:
        headers.append(("Content-Type", content_type))
        headers.append(("Content-Length", str(len(body))))
    if extra_headers:
        for key, val in extra_headers.items():
            headers.append((key, val))
    start_response(_status_line(status), headers)
    return [body] if body else []


def _json_response(start_response: Callable[..., Any], status: int, payload: Any) -> list[bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return _build_response(
        start_response,
        status,
        body,
        "application/json; charset=utf-8",
        {"Cache-Control": "no-store"},
    )


def _error_response(start_response: Callable[..., Any], status: int, message: str) -> list[bytes]:
    return _json_response(start_response, status, {"error": message})


def _check_csrf(environ: dict[str, Any]) -> str | None:
    if environ.get("HTTP_X_REQUESTED_WITH") != "perennote-app":
        return "Missing required X-Requested-With header."
    origin = environ.get("HTTP_ORIGIN")
    if origin:
        origin_host = (urlparse(origin).hostname or "").lower()
        req_host = (environ.get("HTTP_HOST") or "").split(":", 1)[0].lower()
        allowed = {"localhost", "127.0.0.1"}
        if req_host:
            allowed.add(req_host)
        if origin_host not in allowed:
            return f"Disallowed Origin: {origin}"
    return None


def _read_json_body(
    environ: dict[str, Any],
    *,
    allow_empty: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    raw_len = (environ.get("CONTENT_LENGTH") or "").strip()
    if not raw_len:
        length = 0
    else:
        try:
            length = int(raw_len)
        except ValueError:
            return None, "Invalid Content-Length."
    if length < 0 or length > MAX_BODY_BYTES:
        return None, f"Request body must be at most {MAX_BODY_BYTES} bytes."
    if length == 0:
        if allow_empty:
            return {}, None
        return None, f"Request body must be between 1 and {MAX_BODY_BYTES} bytes."
    raw = environ["wsgi.input"].read(length)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"Invalid JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, "Expected a JSON object."
    return parsed, None


def create_wsgi_app(state: PerennoteState | None = None) -> Callable[..., Iterable[bytes]]:
    state_cache: dict[str, PerennoteState] = {}
    state_lock = threading.Lock()

    def _resolve_state(environ: dict[str, Any]) -> PerennoteState:
        if state is not None:
            return state
        raw_dir = (
            str(environ.get("PERENNOTE_DATA_DIR") or "").strip()
            or os.environ.get("PERENNOTE_DATA_DIR", "").strip()
        )
        raw_smtp = (
            str(environ.get("PERENNOTE_SMTP_ENV") or "").strip()
            or os.environ.get("PERENNOTE_SMTP_ENV", "").strip()
        )
        cache_key = f"{raw_dir}|{raw_smtp}"
        with state_lock:
            cached = state_cache.get(cache_key)
            if cached is None:
                smtp_path = Path(raw_smtp).expanduser() if raw_smtp else None
                paths = cfg_mod.PerennotePaths.from_data_dir(
                    raw_dir or None,
                    smtp_env_path=smtp_path,
                )
                cached = PerennoteState(paths)
                state_cache[cache_key] = cached
            return cached

    def wsgi_app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        app_state = _resolve_state(environ)
        method = environ.get("REQUEST_METHOD", "GET").upper()
        path = environ.get("PATH_INFO", "") or "/"
        qs = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=False)

        def qparam(name: str, default: str = "") -> str:
            vals = qs.get(name)
            return vals[0] if vals else default

        if method == "GET":
            if path in ("/", "/index.html"):
                index_file = cfg_mod.STATIC_DIR / "index.html"
                if not index_file.is_file():
                    return _error_response(start_response, HTTPStatus.NOT_FOUND, "index.html not found.")
                return _build_response(
                    start_response,
                    HTTPStatus.OK,
                    index_file.read_bytes(),
                    "text/html; charset=utf-8",
                    {"Cache-Control": "no-cache"},
                )

            if path == "/favicon.ico":
                return _build_response(start_response, HTTPStatus.NO_CONTENT, b"")

            if path == "/api/health":
                return _json_response(start_response, HTTPStatus.OK, {"ok": True})

            if path == "/api/config":
                profile = app_state.get_profile()
                location = str(profile.get("location") or "")
                auth_user = (
                    environ.get("REMOTE_USER")
                    or environ.get("OIDC_CLAIM_email")
                    or environ.get("HTTP_X_FORWARDED_USER")
                    or ""
                )
                footers_meta = [
                    {"id": k, "label": str(v.get("label") or k)}
                    for k, v in (profile.get("footers") or {}).items()
                ]
                return _json_response(
                    start_response,
                    HTTPStatus.OK,
                    {
                        "from_email": profile.get("from_email", ""),
                        "from_name": profile.get("from_name", ""),
                        "default_bcc_email": profile.get("default_bcc_email", ""),
                        "location": location,
                        "default_footer": profile.get("default_footer", "personal"),
                        "footers": footers_meta,
                        "has_signature_image": app_state.get_signature_png(profile) is not None,
                        "smtp_configured": bool(app_state.get_app_password()),
                        "authenticated_user": auth_user,
                        "current_month_year": mailer.current_month_year(),
                        "categories": mailer.CATEGORIES,
                        "templates": mailer.load_templates(
                            app_state.paths.templates_dir,
                            location=location,
                        ),
                        "summary": db_mod.contact_summary(app_state.paths.db_path),
                    },
                )

            if path == "/api/contacts":
                contacts = db_mod.list_contacts(
                    app_state.paths.db_path,
                    wave=qparam("wave"),
                    circle=qparam("circle"),
                    decision=qparam("decision"),
                    q=qparam("q"),
                    has_email=qparam("has_email"),
                )
                return _json_response(
                    start_response,
                    HTTPStatus.OK,
                    {
                        "contacts": contacts,
                        "summary": db_mod.contact_summary(app_state.paths.db_path),
                    },
                )

            if path.startswith("/api/contacts/"):
                cid = unquote(path[len("/api/contacts/"):]).strip()
                contact = db_mod.get_contact(app_state.paths.db_path, cid)
                if not contact:
                    return _error_response(start_response, HTTPStatus.NOT_FOUND, f"Contact not found: {cid}")
                return _json_response(
                    start_response,
                    HTTPStatus.OK,
                    {
                        "contact": contact,
                        "sent_messages": db_mod.list_sent_messages(
                            app_state.paths.db_path,
                            limit=50,
                            contact_id=cid,
                        ),
                        "scheduled_jobs": db_mod.list_scheduled_jobs(
                            app_state.paths.db_path,
                            contact_id=cid,
                        ),
                    },
                )

            if path == "/api/directory":
                try:
                    limit = int(qparam("limit", "200"))
                except ValueError:
                    limit = 200
                entries = db_mod.list_directory(
                    app_state.paths.db_path,
                    q=qparam("q"),
                    limit=limit,
                )
                return _json_response(start_response, HTTPStatus.OK, {"entries": entries})

            if path == "/api/notes":
                return _json_response(
                    start_response,
                    HTTPStatus.OK,
                    {"notes": db_mod.list_drafts(app_state.paths.db_path)},
                )

            if path.startswith("/api/notes/"):
                raw_slug = unquote(path[len("/api/notes/"):])
                try:
                    slug = mailer.validate_slug(raw_slug)
                except ValueError as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                note = db_mod.get_draft(app_state.paths.db_path, slug)
                if not note:
                    return _error_response(start_response, HTTPStatus.NOT_FOUND, f"Note not found: {slug}")
                return _json_response(start_response, HTTPStatus.OK, {"note": note})

            if path == "/api/scheduled":
                return _json_response(
                    start_response,
                    HTTPStatus.OK,
                    {"jobs": db_mod.list_scheduled_jobs(app_state.paths.db_path)},
                )

            if path.startswith("/api/scheduled/") and path.endswith("/view"):
                raw_id = unquote(path[len("/api/scheduled/"):-len("/view")])
                try:
                    job_id = mailer.validate_job_id(raw_id)
                    job = db_mod.get_scheduled_job(app_state.paths.db_path, job_id)
                    if not job:
                        raise FileNotFoundError(f"Scheduled job not found: {job_id}")
                    viewed = mailer.parse_eml_for_view(job["eml_file"], app_state.paths.scheduled_dir)
                    viewed["job"] = job
                except ValueError as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                except FileNotFoundError as exc:
                    return _error_response(start_response, HTTPStatus.NOT_FOUND, str(exc))
                return _json_response(start_response, HTTPStatus.OK, viewed)

            if path.startswith("/api/scheduled/") and path.endswith("/eml"):
                raw_id = unquote(path[len("/api/scheduled/"):-len("/eml")])
                try:
                    job_id = mailer.validate_job_id(raw_id)
                    job = db_mod.get_scheduled_job(app_state.paths.db_path, job_id)
                    if not job:
                        raise FileNotFoundError(f"Scheduled job not found: {job_id}")
                    eml_name = mailer.validate_eml_filename(job["eml_file"])
                    eml_bytes = mailer.load_eml_bytes(eml_name, app_state.paths.scheduled_dir)
                except ValueError as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                except FileNotFoundError as exc:
                    return _error_response(start_response, HTTPStatus.NOT_FOUND, str(exc))
                return _build_response(
                    start_response,
                    HTTPStatus.OK,
                    eml_bytes,
                    "message/rfc822",
                    {
                        "Content-Disposition": f'attachment; filename="{eml_name}"',
                        "Cache-Control": "no-store",
                    },
                )

            if path == "/api/history":
                return _json_response(
                    start_response,
                    HTTPStatus.OK,
                    {"entries": db_mod.list_sent_messages(app_state.paths.db_path, limit=200)},
                )

            if path.startswith("/api/sent/") and path.endswith("/view"):
                filename = unquote(path[len("/api/sent/"):-len("/view")])
                try:
                    viewed = mailer.parse_eml_for_view(filename, app_state.paths.sent_dir)
                except ValueError as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                except FileNotFoundError as exc:
                    return _error_response(start_response, HTTPStatus.NOT_FOUND, str(exc))
                return _json_response(start_response, HTTPStatus.OK, viewed)

            if path.startswith("/api/sent/"):
                filename = unquote(path[len("/api/sent/"):])
                try:
                    clean_name = mailer.validate_eml_filename(filename)
                    eml_bytes = mailer.load_eml_bytes(clean_name, app_state.paths.sent_dir)
                except ValueError as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                except FileNotFoundError as exc:
                    return _error_response(start_response, HTTPStatus.NOT_FOUND, str(exc))
                return _build_response(
                    start_response,
                    HTTPStatus.OK,
                    eml_bytes,
                    "message/rfc822",
                    {
                        "Content-Disposition": f'attachment; filename="{clean_name}"',
                        "Cache-Control": "no-store",
                    },
                )

            if path == "/api/export.xlsx":
                try:
                    with tempfile.TemporaryDirectory() as td:
                        out_file = Path(td) / "export.xlsx"
                        xlsx_io.export_workbook(app_state.paths.db_path, out_file)
                        raw_xlsx = out_file.read_bytes()
                except Exception as exc:
                    return _error_response(start_response, HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))
                today = datetime.now().strftime("%Y%m%d")
                return _build_response(
                    start_response,
                    HTTPStatus.OK,
                    raw_xlsx,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    {
                        "Content-Disposition": f'attachment; filename="perennote-export-{today}.xlsx"',
                        "Cache-Control": "no-store",
                    },
                )

            return _error_response(start_response, HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}")

        if method == "POST":
            csrf_err = _check_csrf(environ)
            if csrf_err:
                return _error_response(start_response, HTTPStatus.FORBIDDEN, csrf_err)

            allow_empty = (
                (path.startswith("/api/scheduled/") and path.endswith("/cancel"))
                or path == "/api/backup"
                or (path.startswith("/api/directory/") and path.endswith("/promote"))
            )
            data, body_err = _read_json_body(environ, allow_empty=allow_empty)
            if body_err or data is None:
                return _error_response(start_response, HTTPStatus.BAD_REQUEST, body_err or "Invalid body.")

            profile = app_state.get_profile()
            location = str(profile.get("location") or "")

            if path == "/api/contacts":
                try:
                    contact = db_mod.create_contact(app_state.paths.db_path, data)
                except ValueError as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                return _json_response(
                    start_response,
                    HTTPStatus.OK,
                    {"contact": contact, "summary": db_mod.contact_summary(app_state.paths.db_path)},
                )

            if path.startswith("/api/contacts/"):
                cid = unquote(path[len("/api/contacts/"):]).strip()
                try:
                    contact = db_mod.update_contact(app_state.paths.db_path, cid, data)
                except ValueError as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                except FileNotFoundError as exc:
                    return _error_response(start_response, HTTPStatus.NOT_FOUND, str(exc))
                return _json_response(
                    start_response,
                    HTTPStatus.OK,
                    {"contact": contact, "summary": db_mod.contact_summary(app_state.paths.db_path)},
                )

            if path.startswith("/api/directory/") and path.endswith("/promote"):
                did = unquote(path[len("/api/directory/"):-len("/promote")]).strip()
                wave = str(data.get("wave") or "B").strip() or "B"
                try:
                    contact = db_mod.promote_directory_entry(app_state.paths.db_path, did, wave=wave)
                except FileNotFoundError as exc:
                    return _error_response(start_response, HTTPStatus.NOT_FOUND, str(exc))
                return _json_response(
                    start_response,
                    HTTPStatus.OK,
                    {"contact": contact, "summary": db_mod.contact_summary(app_state.paths.db_path)},
                )

            if path.startswith("/api/notes/"):
                raw_slug = unquote(path[len("/api/notes/"):])
                try:
                    note = mailer.normalize_note(
                        data,
                        slug=raw_slug,
                        validate_slug_strict=True,
                        default_footer=str(profile.get("default_footer") or "personal"),
                    )
                    saved = db_mod.save_draft(app_state.paths.db_path, note)
                except ValueError as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                return _json_response(start_response, HTTPStatus.OK, {"note": saved})

            if path == "/api/preview":
                try:
                    note_payload = data.get("note", data) if isinstance(data.get("note"), dict) else data
                    note = mailer.normalize_note(
                        note_payload,
                        validate_slug_strict=False,
                        default_footer=str(profile.get("default_footer") or "personal"),
                    )
                    template = mailer.get_template(
                        note["template"],
                        app_state.paths.templates_dir,
                        location=location,
                    )
                    from_email = str(data.get("from_email") or profile.get("from_email") or "").strip()
                    img_src = (
                        app_state.get_signature_data_uri(profile)
                        if note["include_signature_image"]
                        else None
                    )
                    rendered_html = mailer.build_card_html(
                        note,
                        template,
                        profile,
                        img_src=img_src,
                        paper_bg_src=app_state.get_linen_data_uri(),
                        emblem_src=app_state.get_emblem_data_uri(template),
                        from_email=from_email,
                    )
                    rendered_text = mailer.build_plain_text(note, profile, from_email=from_email)
                except (FileNotFoundError, ValueError) as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                return _json_response(
                    start_response,
                    HTTPStatus.OK,
                    {"html": rendered_html, "text": rendered_text},
                )

            if path == "/api/eml":
                try:
                    note_payload = data.get("note", data)
                    note = mailer.normalize_note(
                        note_payload,
                        validate_slug_strict=False,
                        default_footer=str(profile.get("default_footer") or "personal"),
                    )
                    template = mailer.get_template(
                        note["template"],
                        app_state.paths.templates_dir,
                        location=location,
                    )
                    from_email = str(data.get("from_email") or profile.get("from_email") or "")
                    from_name = str(data.get("from_name") or profile.get("from_name") or "")
                    to_addr = str(data.get("to") or note.get("to") or from_email)
                    msg = mailer.build_message(
                        note,
                        template,
                        profile,
                        to_addr=to_addr,
                        from_email=from_email,
                        from_name=from_name,
                        signature_png=app_state.get_signature_png(profile),
                        assets_dir=app_state.paths.assets_dir,
                    )
                except (FileNotFoundError, ValueError) as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                slug = note.get("slug") or "greeting"
                return _build_response(
                    start_response,
                    HTTPStatus.OK,
                    msg.as_bytes(),
                    "message/rfc822",
                    {
                        "Content-Disposition": f'attachment; filename="{slug}.eml"',
                        "Cache-Control": "no-store",
                    },
                )

            if path == "/api/scheduled":
                mode = str(data.get("mode", "live")).strip().lower()
                if mode not in {"test", "live"}:
                    return _error_response(
                        start_response, HTTPStatus.BAD_REQUEST, "mode must be 'test' or 'live'."
                    )
                if not app_state.get_app_password():
                    return _error_response(
                        start_response,
                        HTTPStatus.BAD_REQUEST,
                        "Scheduled sends require a server-configured Gmail App Password in "
                        "~/.config/perennote/smtp.env.",
                    )
                send_at = str(data.get("send_at") or "").strip()
                from_email = str(data.get("from_email") or profile.get("from_email") or "").strip()
                from_name = str(data.get("from_name") or profile.get("from_name") or "").strip()
                try:
                    note_payload = data.get("note", data)
                    note = mailer.normalize_note(
                        note_payload,
                        validate_slug_strict=bool(data.get("save_draft", True) and note_payload.get("slug")),
                        default_footer=str(profile.get("default_footer") or "personal"),
                    )
                    template = mailer.get_template(
                        note["template"],
                        app_state.paths.templates_dir,
                        location=location,
                    )
                    if mode == "test":
                        to_addr = mailer.validate_email_address(from_email, "from_email")
                    else:
                        raw_to = str(data.get("to") or note.get("to") or "").strip()
                        if not raw_to:
                            raise ValueError("Recipient email (To) is required to schedule a live send.")
                        to_addr = mailer.format_recipient_header(raw_to, "to")
                    bcc_addrs = mailer.parse_email_list(data.get("bcc"), "bcc")
                    # Validate send_at and build MIME message BEFORE persisting draft
                    mailer.parse_iso_utc(send_at)
                    msg = mailer.build_message(
                        note,
                        template,
                        profile,
                        to_addr=to_addr,
                        from_email=from_email,
                        from_name=from_name,
                        signature_png=app_state.get_signature_png(profile),
                        assets_dir=app_state.paths.assets_dir,
                    )
                    job = mailer.schedule_message(
                        app_state.paths,
                        msg,
                        note=note,
                        template_id=template["id"],
                        from_email=from_email,
                        from_name=from_name,
                        to_addr=to_addr,
                        bcc_addrs=bcc_addrs,
                        send_at_iso=send_at,
                        is_test=(mode == "test"),
                    )
                    saved_draft = None
                    if data.get("save_draft", True) and note.get("slug"):
                        saved_draft = db_mod.save_draft(app_state.paths.db_path, note)
                except (FileNotFoundError, ValueError) as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                return _json_response(
                    start_response,
                    HTTPStatus.OK,
                    {"ok": True, "job": job, "saved_draft": saved_draft},
                )

            if path.startswith("/api/scheduled/") and path.endswith("/cancel"):
                raw_id = unquote(path[len("/api/scheduled/"):-len("/cancel")])
                try:
                    job = mailer.cancel_scheduled(app_state.paths, raw_id)
                except ValueError as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                except FileNotFoundError as exc:
                    return _error_response(start_response, HTTPStatus.NOT_FOUND, str(exc))
                except RuntimeError as exc:
                    return _error_response(start_response, HTTPStatus.CONFLICT, str(exc))
                return _json_response(start_response, HTTPStatus.OK, {"ok": True, "job": job})

            if path == "/api/send":
                mode = str(data.get("mode", "test")).strip().lower()
                if mode not in {"test", "live"}:
                    return _error_response(
                        start_response, HTTPStatus.BAD_REQUEST, "mode must be 'test' or 'live'."
                    )
                from_email = str(data.get("from_email") or profile.get("from_email") or "").strip()
                from_name = str(data.get("from_name") or profile.get("from_name") or "").strip()
                try:
                    note_payload = data.get("note", data)
                    note = mailer.normalize_note(
                        note_payload,
                        validate_slug_strict=bool(data.get("save_draft") and note_payload.get("slug")),
                        default_footer=str(profile.get("default_footer") or "personal"),
                    )
                    template = mailer.get_template(
                        note["template"],
                        app_state.paths.templates_dir,
                        location=location,
                    )
                    if mode == "test":
                        to_addr = mailer.validate_email_address(from_email, "from_email")
                    else:
                        raw_to = str(data.get("to") or note.get("to") or "").strip()
                        if not raw_to:
                            raise ValueError("Recipient email (To) is required for live send.")
                        to_addr = mailer.format_recipient_header(raw_to, "to")
                    bcc_addrs = mailer.parse_email_list(data.get("bcc"), "bcc")
                    msg = mailer.build_message(
                        note,
                        template,
                        profile,
                        to_addr=to_addr,
                        from_email=from_email,
                        from_name=from_name,
                        signature_png=app_state.get_signature_png(profile),
                        assets_dir=app_state.paths.assets_dir,
                    )
                except (FileNotFoundError, ValueError) as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))

                raw_pw = str(data.get("app_password") or "").strip()
                app_password = raw_pw.replace(" ", "") if raw_pw else app_state.get_app_password()
                if not app_password:
                    return _error_response(
                        start_response,
                        HTTPStatus.BAD_REQUEST,
                        "No Gmail App Password configured. Enter one in Sender & SMTP "
                        "or set GMAIL_APP_PASSWORD in ~/.config/perennote/smtp.env.",
                    )

                if data.get("save_draft") and note.get("slug"):
                    db_mod.save_draft(app_state.paths.db_path, note)

                try:
                    mailer.send_via_gmail_smtp(msg, from_email, app_password, bcc_addrs=bcc_addrs)
                except smtplib.SMTPAuthenticationError as exc:
                    db_mod.insert_sent_message(
                        app_state.paths.db_path,
                        {
                            "contact_id": note.get("contact_id", ""),
                            "slug": note.get("slug", ""),
                            "template": template["id"],
                            "from": from_email,
                            "to": to_addr,
                            "bcc": bcc_addrs,
                            "subject": str(msg["Subject"]),
                            "is_test": mode == "test",
                            "status": "error",
                            "error": f"SMTPAuthenticationError ({exc.smtp_code})",
                        },
                    )
                    return _error_response(
                        start_response,
                        HTTPStatus.BAD_GATEWAY,
                        f"Gmail SMTP authentication failed (code {exc.smtp_code}).",
                    )
                except Exception as exc:
                    db_mod.insert_sent_message(
                        app_state.paths.db_path,
                        {
                            "contact_id": note.get("contact_id", ""),
                            "slug": note.get("slug", ""),
                            "template": template["id"],
                            "from": from_email,
                            "to": to_addr,
                            "bcc": bcc_addrs,
                            "subject": str(msg["Subject"]),
                            "is_test": mode == "test",
                            "status": "error",
                            "error": str(exc),
                        },
                    )
                    return _error_response(start_response, HTTPStatus.BAD_GATEWAY, f"Failed to send email: {exc}")

                # Post-SMTP archiving & logging isolated from delivery success
                eml_file = ""
                archive_warning = ""
                try:
                    eml_file = mailer.save_sent_eml(
                        msg,
                        archive_dir=app_state.paths.sent_dir,
                        slug=note.get("slug", ""),
                        to_addr=to_addr,
                        is_test=(mode == "test"),
                    )
                except Exception as exc:
                    archive_warning = f"Email sent, but saving .eml archive failed: {exc}"
                    sys.stderr.write(f"[perennote] WARNING: {archive_warning}\n")

                sent_at = datetime.now(tz=timezone.utc).isoformat()
                try:
                    db_mod.insert_sent_message(
                        app_state.paths.db_path,
                        {
                            "contact_id": note.get("contact_id", ""),
                            "slug": note.get("slug", ""),
                            "template": template["id"],
                            "from": from_email,
                            "to": to_addr,
                            "bcc": bcc_addrs,
                            "subject": str(msg["Subject"]),
                            "is_test": mode == "test",
                            "status": "sent",
                            "eml_file": eml_file,
                            "error": archive_warning,
                            "timestamp": sent_at,
                        },
                    )
                except Exception as exc:
                    msg_warn = f"Email sent, but recording sent history failed: {exc}"
                    archive_warning = f"{archive_warning}; {msg_warn}".strip("; ")
                    sys.stderr.write(f"[perennote] WARNING: {msg_warn}\n")

                if mode == "live" and note.get("contact_id"):
                    db_mod.mark_contact_outreach(
                        app_state.paths.db_path,
                        note["contact_id"],
                        decision="Sent",
                        sent_on=sent_at[:10],
                    )

                resp_payload: dict[str, Any] = {
                    "ok": True,
                    "mode": mode,
                    "to": to_addr,
                    "bcc": bcc_addrs,
                    "subject": str(msg["Subject"]),
                    "eml_file": eml_file,
                }
                if archive_warning:
                    resp_payload["archive_warning"] = archive_warning
                return _json_response(start_response, HTTPStatus.OK, resp_payload)

            if path == "/api/backup":
                push = bool(data.get("push", True))
                try:
                    result = backup_mod.backup_data_repo(app_state.paths, push=push)
                except Exception as exc:
                    return _error_response(start_response, HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))
                return _json_response(start_response, HTTPStatus.OK, result)

            return _error_response(start_response, HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}")

        if method == "DELETE":
            csrf_err = _check_csrf(environ)
            if csrf_err:
                return _error_response(start_response, HTTPStatus.FORBIDDEN, csrf_err)
            if path.startswith("/api/notes/"):
                raw_slug = unquote(path[len("/api/notes/"):])
                try:
                    slug = mailer.validate_slug(raw_slug)
                except ValueError as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                if not db_mod.delete_draft(app_state.paths.db_path, slug):
                    return _error_response(start_response, HTTPStatus.NOT_FOUND, f"Note not found: {slug}")
                return _json_response(start_response, HTTPStatus.OK, {"deleted": slug})
            if path.startswith("/api/scheduled/"):
                raw_id = unquote(path[len("/api/scheduled/"):])
                try:
                    mailer.delete_scheduled(app_state.paths, raw_id)
                except ValueError as exc:
                    return _error_response(start_response, HTTPStatus.BAD_REQUEST, str(exc))
                except FileNotFoundError as exc:
                    return _error_response(start_response, HTTPStatus.NOT_FOUND, str(exc))
                except RuntimeError as exc:
                    return _error_response(start_response, HTTPStatus.CONFLICT, str(exc))
                return _json_response(start_response, HTTPStatus.OK, {"deleted": raw_id})
            return _error_response(start_response, HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}")

        return _error_response(
            start_response, HTTPStatus.METHOD_NOT_ALLOWED, f"Method not allowed: {method}"
        )

    return wsgi_app
