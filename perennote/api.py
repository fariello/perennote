"""FastAPI ASGI backend for Perennote v1.0.0.

Provides workspace-scoped Personal Relationship Management (PRM) REST APIs,
database-polled Server-Sent Events (SSE) for async/scheduled job progress,
embedded single-loop async job runner wiring via FastAPI ``lifespan``,
commit-safe orphan blob cleanup hooks, lossless ``.xlsx`` import/export, and
optional compiled static frontend serving from ``perennote/static/dist/``
without shadowing ``/api/*`` 404 responses.
"""

from __future__ import annotations

import asyncio
import calendar
import json
import os
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from starlette.routing import Match, Route

from . import card_renderer
from . import config as cfg_mod
from . import crypto as crypto_mod
from . import dedupe as dedupe_mod
from . import llm_providers
from . import mailer
from . import media_pipeline
from . import net_guard
from . import png_renderer as png_renderer_mod
from . import social as social_mod
from . import xlsx_io
from .auth import (
    RATE_LIMIT_CATEGORY_LLM,
    RATE_LIMIT_CATEGORY_MAIL,
    AuthAdapter,
    AuthContext,
    OIDCAuthAdapter,
    build_auth_adapter_from_env,
    build_llm_rate_cap_hook,
    create_invite,
    enforce_workspace_rate_limit,
    issue_csrf_cookie,
    require_instance_admin,
    require_workspace_owner,
    resolve_default_rate_limits_from_env,
    resolve_perennote_mode,
)
from .db_session import (
    TargetMismatchError,
    TenantIsolationError,
    WorkspaceScopedSession,
    create_db_engine,
    open_system_session,
    open_workspace_session,
    resolve_database_url,
)
from .jobs import (
    CARD_PNG_RENDER_JOB_TYPE,
    LINKEDIN_PUBLISH_JOB_TYPE,
    LLM_API_KEY_CREDENTIAL_PURPOSE,
    AsyncJobRunner,
    GenerationRateCapHook,
    JobRegistry,
    record_sent_email_interaction,
    redact_job_error,
    register_card_png_render_handler,
    register_generation_job_handler,
    register_linkedin_publish_handler,
    resolve_target_person_ids,
)
from .mail_transport import (
    DEFAULT_SMTP_PURPOSE,
    GMAIL_OAUTH_CREDENTIAL_PURPOSE,
    GmailOAuthConfig,
    MailConfigurationError,
    MailTransportAdapter,
    MailTransportError,
    SMTPMailTransportAdapter,
    build_gmail_authorize_url,
    build_hosted_smtp_host_validator,
    build_mail_transport_from_env,
    disconnect_gmail_credential,
    exchange_gmail_code,
    get_gmail_connection_status,
    store_gmail_tokens,
)
from .media_store import (
    BlobNotFoundError,
    LocalMediaStoreAdapter,
    MediaStoreAdapter,
    attach_blob_cleanup_hooks,
    build_media_store_from_env,
)
from .models import (
    VALID_DECISIONS,
    VALID_OCCASION_TYPES,
    VALID_RATE_LIMIT_CATEGORIES,
    VALID_RECURRENCES,
    BackgroundJob,
    Campaign,
    CampaignItem,
    CardDraft,
    DirectoryEntry,
    DuplicatePairIgnore,
    GenerationJob,
    Household,
    Interaction,
    InteractionParticipant,
    Invite,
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
    WorkspaceRateLimit,
    new_id,
    utc_now,
)

MAX_XLSX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_WRITING_STYLE_BYTES = 128 * 1024
ASYNC_TERMINAL_STATUSES = frozenset({"succeeded", "failed", "timed_out"})
SCHEDULED_TERMINAL_STATUSES = frozenset({"sent", "failed", "cancelled", "stale_review_required"})


# ---------------------------------------------------------------------------
# Serialization and helper functions
# ---------------------------------------------------------------------------


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_dt(dt: datetime | None) -> str | None:
    utc = _as_utc(dt)
    return utc.isoformat() if utc is not None else None


def _parse_json_obj(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _parse_json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def _serialize_channel(ch: PersonChannel) -> dict[str, Any]:
    return {
        "id": ch.id,
        "workspace_id": ch.workspace_id,
        "person_id": ch.person_id,
        "channel_type": ch.channel_type,
        "label": ch.label,
        "value": ch.value,
        "is_primary": bool(ch.is_primary),
        "verified": bool(ch.verified),
        "source": ch.source,
        "created_at": _iso_dt(ch.created_at),
        "updated_at": _iso_dt(ch.updated_at),
    }


def _serialize_occasion(occ: OccasionDate) -> dict[str, Any]:
    return {
        "id": occ.id,
        "workspace_id": occ.workspace_id,
        "person_id": occ.person_id,
        "occasion_type": occ.occasion_type,
        "label": occ.label,
        "raw_date": occ.raw_date,
        "month": occ.month,
        "day": occ.day,
        "year": occ.year,
        "recurrence": occ.recurrence,
        "notes": occ.notes,
        "created_at": _iso_dt(occ.created_at),
        "updated_at": _iso_dt(occ.updated_at),
    }


def _serialize_person(
    p: Person,
    *,
    channels: list[PersonChannel] | None = None,
    occasions: list[OccasionDate] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": p.id,
        "workspace_id": p.workspace_id,
        "household_id": p.household_id,
        "name": p.name,
        "salutation_name": p.salutation_name,
        "circle": p.circle,
        "history": p.history,
        "private_notes": p.private_notes,
        "private_notes_url": p.private_notes_url,
        "followup_plan": p.followup_plan,
        "geography": p.geography,
        "affiliation": p.affiliation,
        "position": p.position,
        "address_source": p.address_source,
        "address_source_url": p.address_source_url,
        "evidence": p.evidence,
        "evidence_url": p.evidence_url,
        "connected_date": p.connected_date,
        "latest_sample": p.latest_sample,
        "keep_in_touch_days": p.keep_in_touch_days,
        "last_contacted_at": _iso_dt(p.last_contacted_at),
        "extra_links": _parse_json_obj(p.extra_links_json),
        "extra_comments": _parse_json_obj(p.extra_comments_json),
        "sort_order": p.sort_order,
        "is_placeholder": bool(p.is_placeholder),
        "created_at": _iso_dt(p.created_at),
        "updated_at": _iso_dt(p.updated_at),
    }
    if channels is not None:
        out["channels"] = [_serialize_channel(c) for c in channels]
    if occasions is not None:
        out["occasions"] = [_serialize_occasion(o) for o in occasions]
    return out


def _serialize_directory_entry(entry: DirectoryEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "workspace_id": entry.workspace_id,
        "name": entry.name,
        "status_at_import": entry.status_at_import,
        "organization": entry.organization,
        "role_at_export": entry.role_at_export,
        "connected_date": entry.connected_date,
        "messages_out_in": entry.messages_out_in,
        "endorsements": entry.endorsements,
        "linkedin_url": entry.linkedin_url,
        "export_email": entry.export_email,
        "promoted_person_id": entry.promoted_person_id,
        "extra_links": _parse_json_obj(entry.extra_links_json),
        "extra_comments": _parse_json_obj(entry.extra_comments_json),
        "created_at": _iso_dt(entry.created_at),
        "updated_at": _iso_dt(entry.updated_at),
    }


def _serialize_household(h: Household, members: list[Person] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": h.id,
        "workspace_id": h.workspace_id,
        "name": h.name,
        "salutation_name": h.salutation_name,
        "postal_address": h.postal_address,
        "notes": h.notes,
        "created_at": _iso_dt(h.created_at),
        "updated_at": _iso_dt(h.updated_at),
    }
    if members is not None:
        out["member_ids"] = [m.id for m in members]
        out["members"] = [
            {"id": m.id, "name": m.name, "salutation_name": m.salutation_name}
            for m in members
        ]
    return out


def _serialize_campaign(c: Campaign, counts: dict[str, int] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": c.id,
        "workspace_id": c.workspace_id,
        "name": c.name,
        "occasion_type": c.occasion_type,
        "description": c.description,
        "status": c.status,
        "default_template": c.default_template,
        "created_at": _iso_dt(c.created_at),
        "updated_at": _iso_dt(c.updated_at),
    }
    if counts is not None:
        out["decision_counts"] = counts
    return out


def _serialize_campaign_item(ci: CampaignItem) -> dict[str, Any]:
    return {
        "id": ci.id,
        "workspace_id": ci.workspace_id,
        "campaign_id": ci.campaign_id,
        "person_id": ci.person_id,
        "household_id": ci.household_id,
        "wave": ci.wave,
        "decision": ci.decision,
        "note_idea": ci.note_idea,
        "note_idea_comment": ci.note_idea_comment,
        "approved_detail": ci.approved_detail,
        "sent_on": ci.sent_on,
        "sort_order": ci.sort_order,
        "created_at": _iso_dt(ci.created_at),
        "updated_at": _iso_dt(ci.updated_at),
    }


def _serialize_draft(d: CardDraft) -> dict[str, Any]:
    return {
        "id": d.id,
        "workspace_id": d.workspace_id,
        "slug": d.slug,
        "campaign_item_id": d.campaign_item_id,
        "person_id": d.person_id,
        "household_id": d.household_id,
        "signer_group_id": d.signer_group_id,
        "photo_media_asset_id": d.photo_media_asset_id,
        "media_asset_id": d.photo_media_asset_id,
        "photo_layout": d.photo_layout,
        "photo_caption": d.photo_caption,
        "occasion_type": d.occasion_type,
        "template": d.template,
        "to_addrs": _parse_json_list(d.to_addrs_json),
        "subject": d.subject,
        "title": d.title,
        "subtitle": d.subtitle,
        "salutation": d.salutation,
        "paragraphs": _parse_json_list(d.paragraphs_json),
        "closing": d.closing,
        "include_signature_image": bool(d.include_signature_image),
        "footer_style": d.footer_style,
        "created_at": _iso_dt(d.created_at),
        "updated_at": _iso_dt(d.updated_at),
    }


def _serialize_media_asset(asset: MediaAsset) -> dict[str, Any]:
    return {
        "id": asset.id,
        "workspace_id": asset.workspace_id,
        "asset_kind": asset.asset_kind,
        "blob_key": asset.blob_key,
        "content_type": asset.content_type,
        "byte_size": int(asset.byte_size or 0),
        "width": asset.width,
        "height": asset.height,
        "sha256": asset.sha256,
        "original_filename": asset.original_filename,
        "alt_text": asset.alt_text,
        "caption": asset.caption,
        "content_url": f"api/media/{asset.id}",
        "created_at": _iso_dt(asset.created_at),
        "updated_at": _iso_dt(asset.updated_at),
    }


def _serialize_signer(signer: Signer) -> dict[str, Any]:
    return {
        "id": signer.id,
        "workspace_id": signer.workspace_id,
        "display_name": signer.display_name,
        "signature_name": signer.signature_name,
        "email": signer.email,
        "title": signer.title,
        "signature_media_asset_id": signer.signature_media_asset_id,
        "footer_lines": _parse_json_list(signer.footer_lines_json),
        "footer_links": _parse_json_list(signer.footer_links_json),
        "created_at": _iso_dt(signer.created_at),
        "updated_at": _iso_dt(signer.updated_at),
    }


def _serialize_signer_group(
    group: SignerGroup,
    members: list[tuple[SignerGroupMember, Signer | None]] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": group.id,
        "workspace_id": group.workspace_id,
        "name": group.name,
        "slug": group.slug,
        "closing_default": group.closing_default,
        "non_signing_names": _parse_json_list(group.non_signing_names_json),
        "footer_style": group.footer_style,
        "footer_name": group.footer_name,
        "footer_lines": _parse_json_list(group.footer_lines_json),
        "footer_links": _parse_json_list(group.footer_links_json),
        "style_notes_md": group.style_notes_md,
        "is_default": bool(group.is_default),
        "created_at": _iso_dt(group.created_at),
        "updated_at": _iso_dt(group.updated_at),
    }
    if members is not None:
        out["member_signer_ids"] = [row.signer_id for row, _ in members]
        out["members"] = [
            {
                "id": row.id,
                "signer_id": row.signer_id,
                "position": int(row.position),
                "display_name": signer.display_name if signer is not None else "",
                "signature_name": signer.signature_name if signer is not None else "",
                "title": signer.title if signer is not None else "",
                "signature_media_asset_id": (
                    signer.signature_media_asset_id if signer is not None else None
                ),
            }
            for row, signer in members
        ]
    return out


def _serialize_interaction(
    inter: Interaction,
    participants: list[tuple[InteractionParticipant, Person | None]],
) -> dict[str, Any]:
    return {
        "id": inter.id,
        "workspace_id": inter.workspace_id,
        "interaction_type": inter.interaction_type,
        "direction": inter.direction,
        "subject": inter.subject,
        "summary": inter.summary,
        "occurred_at": _iso_dt(inter.occurred_at),
        "sent_message_id": inter.sent_message_id,
        "social_post_id": inter.social_post_id,
        "scheduled_job_id": inter.scheduled_job_id,
        "participants": [
            {
                "id": part.id,
                "person_id": part.person_id,
                "role": part.role,
                "person_name": person.name if person is not None else "",
            }
            for part, person in participants
        ],
        "created_at": _iso_dt(inter.created_at),
        "updated_at": _iso_dt(inter.updated_at),
    }


def _serialize_scheduled_job(job: ScheduledJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "workspace_id": job.workspace_id,
        "card_draft_id": job.card_draft_id,
        "person_id": job.person_id,
        "household_id": job.household_id,
        "slug": job.slug,
        "status": job.status,
        "send_at": _iso_dt(job.send_at),
        "sending_started_at": _iso_dt(job.sending_started_at),
        "sent_at": _iso_dt(job.sent_at),
        "cancelled_at": _iso_dt(job.cancelled_at),
        "template": job.template,
        "from_email": job.from_email,
        "from_name": job.from_name,
        "to_addr": job.to_addr,
        "bcc": _parse_json_list(job.bcc_json),
        "subject": job.subject,
        "is_test": bool(job.is_test),
        "eml_blob_key": job.eml_blob_key,
        "sent_eml_blob_key": job.sent_eml_blob_key,
        "error": redact_job_error(job.error),
        "created_at": _iso_dt(job.created_at),
        "updated_at": _iso_dt(job.updated_at),
    }


def _serialize_sent_message(sm: SentMessage) -> dict[str, Any]:
    return {
        "id": sm.id,
        "workspace_id": sm.workspace_id,
        "card_draft_id": sm.card_draft_id,
        "scheduled_job_id": sm.scheduled_job_id,
        "person_id": sm.person_id,
        "household_id": sm.household_id,
        "slug": sm.slug,
        "template": sm.template,
        "from_email": sm.from_email,
        "to_addr": sm.to_addr,
        "bcc": _parse_json_list(sm.bcc_json),
        "subject": sm.subject,
        "is_test": bool(sm.is_test),
        "status": sm.status,
        "eml_blob_key": sm.eml_blob_key,
        "archive_warning": redact_job_error(sm.archive_warning),
        "error": redact_job_error(sm.error),
        "sent_at": _iso_dt(sm.sent_at),
        "created_at": _iso_dt(sm.created_at),
        "updated_at": _iso_dt(sm.updated_at),
    }


def _safe_date(year: int, month: int, day: int) -> date:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last_day))


def _next_occurrence_date(occ: OccasionDate, as_of: date) -> date | None:
    if occ.month is None or occ.day is None:
        return None
    if not (1 <= occ.month <= 12 and 1 <= occ.day <= 31):
        return None
    if occ.recurrence == "annual":
        candidate = _safe_date(as_of.year, occ.month, occ.day)
        if candidate < as_of:
            candidate = _safe_date(as_of.year + 1, occ.month, occ.day)
        return candidate
    target_year = occ.year if occ.year is not None else as_of.year
    return _safe_date(target_year, occ.month, occ.day)


def _default_to_addrs_for_target(
    session: WorkspaceScopedSession,
    *,
    person_id: str | None,
    household_id: str | None,
) -> list[str]:
    """Snapshot primary email channels for the targeted person or every member of the targeted household."""
    person_ids = resolve_target_person_ids(
        session,
        person_id=person_id,
        household_id=household_id,
    )
    if not person_ids:
        return []

    channels = list(
        session.scalars(
            select(PersonChannel)
            .where(
                PersonChannel.person_id.in_(person_ids),
                PersonChannel.channel_type == "email",
            )
            .order_by(
                PersonChannel.is_primary.desc(),
                PersonChannel.verified.desc(),
                PersonChannel.created_at.asc(),
                PersonChannel.id.asc(),
            )
        ).all()
    )
    primary_by_person: dict[str, str] = {}
    for ch in channels:
        if ch.person_id not in primary_by_person and ch.value.strip():
            primary_by_person[ch.person_id] = ch.value.strip()

    result: list[str] = []
    seen: set[str] = set()
    for pid in person_ids:
        addr = primary_by_person.get(pid)
        if addr and addr.lower() not in seen:
            seen.add(addr.lower())
            result.append(addr)
    return result


def _validate_xor_target(person_id: str | None, household_id: str | None) -> None:
    has_person = bool(person_id and person_id.strip())
    has_household = bool(household_id and household_id.strip())
    if has_person == has_household:
        raise HTTPException(
            status_code=422,
            detail="Exactly one of person_id or household_id must be provided (exclusive-OR).",
        )


def _workspace_profile_dict(workspace: Workspace | None, fallback_profile: dict[str, Any]) -> dict[str, Any]:
    merged = json.loads(json.dumps(fallback_profile))
    if workspace is not None:
        if workspace.from_name:
            merged["from_name"] = workspace.from_name
        if workspace.from_email:
            merged["from_email"] = workspace.from_email
        if workspace.default_bcc_email is not None:
            merged["default_bcc_email"] = workspace.default_bcc_email
        if workspace.location:
            merged["location"] = workspace.location
        if workspace.default_footer_key:
            merged["default_footer"] = workspace.default_footer_key
        settings = _parse_json_obj(workspace.settings_json)
        if isinstance(settings.get("footers"), dict):
            merged["footers"] = settings["footers"]
        if settings.get("signature_name"):
            merged["signature_name"] = settings["signature_name"]
    return merged


def _extract_generation_prompt_snippets(request_json: str | None) -> tuple[str, ...]:
    req = _parse_json_obj(request_json)
    out: list[str] = []
    for key in ("approved_context", "private_context", "user_guidance", "writing_style_md", "style_notes_md"):
        val = req.get(key)
        if isinstance(val, str) and val.strip():
            out.append(val.strip())
    return tuple(out)


def _serialize_llm_backend(backend: LLMBackend) -> dict[str, Any]:
    return {
        "id": backend.id,
        "workspace_id": backend.workspace_id,
        "name": backend.name,
        "driver_type": backend.driver_type,
        "is_local_cli": backend.driver_type in llm_providers.LOCAL_CLI_DRIVERS,
        "model": backend.model,
        "base_url": backend.base_url,
        "has_api_key": bool(backend.credential_id),
        "config": _parse_json_obj(backend.config_json),
        "is_default": bool(backend.is_default),
        "enabled": bool(backend.enabled),
        "created_at": _iso_dt(backend.created_at),
        "updated_at": _iso_dt(backend.updated_at),
    }


def _serialize_generation_job(job: GenerationJob) -> dict[str, Any]:
    snippets = _extract_generation_prompt_snippets(job.request_json)
    redacted_error = llm_providers.redact_llm_text(job.error or "", prompt_snippets=snippets)
    variants = _parse_json_list(job.variants_json) if job.status == "succeeded" else []
    req = _parse_json_obj(job.request_json)
    return {
        "id": job.id,
        "job_id": job.id,
        "workspace_id": job.workspace_id,
        "card_draft_id": job.card_draft_id,
        "llm_backend_id": job.llm_backend_id,
        "status": job.status,
        "occasion_type": str(req.get("occasion_type") or ""),
        "signer_group_id": req.get("signer_group_id"),
        "include_writing_style": bool(req.get("include_writing_style", True)),
        "variants": variants,
        "variants_count": len(variants),
        "error": redacted_error,
        "timeout_seconds": int(job.timeout_seconds or 60),
        "terminal": job.status in ASYNC_TERMINAL_STATUSES,
        "started_at": _iso_dt(job.started_at),
        "finished_at": _iso_dt(job.finished_at),
        "created_at": _iso_dt(job.created_at),
        "updated_at": _iso_dt(job.updated_at),
    }


def _serialize_background_job(job: BackgroundJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "job_id": job.id,
        "job_kind": "background",
        "workspace_id": job.workspace_id,
        "card_draft_id": job.card_draft_id,
        "job_type": job.job_type,
        "status": job.status,
        "result": _parse_json_obj(job.result_json) if job.status == "succeeded" else {},
        "error": redact_job_error(job.error),
        "timeout_seconds": int(job.timeout_seconds or 60),
        "terminal": job.status in ASYNC_TERMINAL_STATUSES,
        "started_at": _iso_dt(job.started_at),
        "finished_at": _iso_dt(job.finished_at),
        "created_at": _iso_dt(job.created_at),
        "updated_at": _iso_dt(job.updated_at),
    }


def _serialize_social_post(post: SocialPost) -> dict[str, Any]:
    return {
        "id": post.id,
        "workspace_id": post.workspace_id,
        "card_draft_id": post.card_draft_id,
        "media_asset_id": post.media_asset_id,
        "platform": post.platform,
        "visibility": post.visibility,
        "caption": post.caption,
        "status": post.status,
        "external_post_id": post.external_post_id,
        "external_url": post.external_url,
        "error": redact_job_error(post.error),
        "published_at": _iso_dt(post.published_at),
        "created_at": _iso_dt(post.created_at),
        "updated_at": _iso_dt(post.updated_at),
    }


def _read_job_snapshot(engine: Engine, workspace_id: str, job_id: str) -> dict[str, Any] | None:
    """Open and immediately close a short-lived ``WorkspaceScopedSession`` to fetch a redacted job snapshot."""
    with open_workspace_session(engine, workspace_id) as session:
        bg = session.scalars(select(BackgroundJob).where(BackgroundJob.id == job_id)).first()
        if bg is not None:
            return {
                "job_id": bg.id,
                "job_kind": "background",
                "job_type": bg.job_type,
                "status": bg.status,
                "error": redact_job_error(bg.error),
                "result": _parse_json_obj(bg.result_json) if bg.status == "succeeded" else {},
                "started_at": _iso_dt(bg.started_at),
                "finished_at": _iso_dt(bg.finished_at),
                "updated_at": _iso_dt(bg.updated_at),
                "terminal": bg.status in ASYNC_TERMINAL_STATUSES,
            }

        gen = session.scalars(select(GenerationJob).where(GenerationJob.id == job_id)).first()
        if gen is not None:
            snippets = _extract_generation_prompt_snippets(gen.request_json)
            variants = _parse_json_list(gen.variants_json) if gen.status == "succeeded" else []
            return {
                "job_id": gen.id,
                "job_kind": "generation",
                "job_type": "generation",
                "status": gen.status,
                "error": llm_providers.redact_llm_text(gen.error or "", prompt_snippets=snippets),
                "variants_count": len(variants),
                "started_at": _iso_dt(gen.started_at),
                "finished_at": _iso_dt(gen.finished_at),
                "updated_at": _iso_dt(gen.updated_at),
                "terminal": gen.status in ASYNC_TERMINAL_STATUSES,
            }

        sched = session.scalars(select(ScheduledJob).where(ScheduledJob.id == job_id)).first()
        if sched is not None:
            return {
                "job_id": sched.id,
                "job_kind": "scheduled",
                "job_type": "scheduled_email",
                "status": sched.status,
                "error": redact_job_error(sched.error),
                "send_at": _iso_dt(sched.send_at),
                "sent_at": _iso_dt(sched.sent_at),
                "updated_at": _iso_dt(sched.updated_at),
                "terminal": sched.status in SCHEDULED_TERMINAL_STATUSES,
            }
    return None


def _handle_db_commit(session: WorkspaceScopedSession) -> None:
    try:
        session.commit()
    except TargetMismatchError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except TenantIsolationError as exc:
        session.rollback()
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except IntegrityError as exc:
        session.rollback()
        msg = str(exc.orig or exc)
        lower = msg.lower()
        if "check constraint" in lower or "xor" in lower or "valid" in lower:
            raise HTTPException(status_code=422, detail=f"Constraint violation: {msg}") from None
        raise HTTPException(status_code=409, detail=f"Database integrity conflict: {msg}") from None


# ---------------------------------------------------------------------------
# Pydantic request schemas
# ---------------------------------------------------------------------------


class ChannelInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel_type: str = Field(..., min_length=1, max_length=32)
    label: str = Field(default="", max_length=64)
    value: str = Field(..., min_length=1)
    is_primary: bool = False
    verified: bool = False
    source: str = Field(default="", max_length=255)


class ChannelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel_type: str | None = Field(default=None, min_length=1, max_length=32)
    label: str | None = Field(default=None, max_length=64)
    value: str | None = Field(default=None, min_length=1)
    is_primary: bool | None = None
    verified: bool | None = None
    source: str | None = Field(default=None, max_length=255)


class OccasionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_id: str | None = None
    occasion_type: str = Field(..., min_length=1, max_length=32)
    label: str = Field(default="", max_length=255)
    raw_date: str = Field(default="", max_length=64)
    month: int | None = Field(default=None, ge=1, le=12)
    day: int | None = Field(default=None, ge=1, le=31)
    year: int | None = Field(default=None, ge=1, le=9999)
    recurrence: str = Field(default="annual", max_length=32)
    notes: str = ""


class OccasionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    occasion_type: str | None = Field(default=None, min_length=1, max_length=32)
    label: str | None = Field(default=None, max_length=255)
    raw_date: str | None = Field(default=None, max_length=64)
    month: int | None = Field(default=None, ge=1, le=12)
    day: int | None = Field(default=None, ge=1, le=31)
    year: int | None = Field(default=None, ge=1, le=9999)
    recurrence: str | None = Field(default=None, max_length=32)
    notes: str | None = None


class PersonCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    household_id: str | None = None
    salutation_name: str = ""
    circle: str = ""
    history: str = ""
    private_notes: str = ""
    private_notes_url: str = ""
    followup_plan: str = ""
    geography: str = ""
    affiliation: str = ""
    position: str = ""
    address_source: str = ""
    address_source_url: str = ""
    evidence: str = ""
    evidence_url: str = ""
    connected_date: str = ""
    latest_sample: str = ""
    keep_in_touch_days: int | None = Field(default=None, ge=1, le=3650)
    last_contacted_at: datetime | None = None
    extra_links: dict[str, str] = Field(default_factory=dict)
    extra_comments: dict[str, str] = Field(default_factory=dict)
    sort_order: int = 100000
    is_placeholder: bool = False
    channels: list[ChannelInput] = Field(default_factory=list)
    occasions: list[OccasionInput] = Field(default_factory=list)


class PersonUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    household_id: str | None = None
    salutation_name: str | None = None
    circle: str | None = None
    history: str | None = None
    private_notes: str | None = None
    private_notes_url: str | None = None
    followup_plan: str | None = None
    geography: str | None = None
    affiliation: str | None = None
    position: str | None = None
    address_source: str | None = None
    address_source_url: str | None = None
    evidence: str | None = None
    evidence_url: str | None = None
    connected_date: str | None = None
    latest_sample: str | None = None
    keep_in_touch_days: int | None = Field(default=None, ge=1, le=3650)
    last_contacted_at: datetime | None = None
    extra_links: dict[str, str] | None = None
    extra_comments: dict[str, str] | None = None
    sort_order: int | None = None
    is_placeholder: bool | None = None


class DirectoryEntryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    status_at_import: str = ""
    organization: str = ""
    role_at_export: str = ""
    connected_date: str = ""
    messages_out_in: str = ""
    endorsements: str = ""
    linkedin_url: str = ""
    export_email: str = ""


class DirectoryPromoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    circle: str = ""
    salutation_name: str = ""
    campaign_id: str | None = None
    wave: str = ""
    affiliation: str | None = None
    position: str | None = None
    geography: str = ""
    export_email: str | None = None
    linkedin_url: str | None = None
    history: str = ""
    private_notes: str = ""
    private_notes_url: str = ""
    followup_plan: str = ""
    address_source: str = ""
    keep_in_touch_days: int | None = None
    link_to_person_id: str | None = None


class DuplicateIgnoreInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_a_id: str = Field(..., min_length=1, max_length=128)
    person_b_id: str = Field(..., min_length=1, max_length=128)
    reason: str = ""


class MergePeopleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keep_person_id: str = Field(..., min_length=1, max_length=128)
    merge_person_id: str = Field(..., min_length=1, max_length=128)
    fields: dict[str, Any] = Field(default_factory=dict)


class HouseholdCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    salutation_name: str = ""
    postal_address: str = ""
    notes: str = ""
    member_ids: list[str] = Field(default_factory=list)


class HouseholdUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    salutation_name: str | None = None
    postal_address: str | None = None
    notes: str | None = None
    member_ids: list[str] | None = None


class CampaignCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    occasion_type: str = "holiday"
    description: str = ""
    status: str = "active"
    default_template: str = "holiday-classic"


class CampaignUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    occasion_type: str | None = None
    description: str | None = None
    status: str | None = None
    default_template: str | None = None


class CampaignItemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_id: str | None = None
    household_id: str | None = None
    wave: str = ""
    decision: str = "Review"
    note_idea: str = ""
    note_idea_comment: str = ""
    approved_detail: str = ""
    sent_on: str = ""
    sort_order: int = 100000


class CampaignItemUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_id: str | None = None
    household_id: str | None = None
    wave: str | None = None
    decision: str | None = None
    note_idea: str | None = None
    note_idea_comment: str | None = None
    approved_detail: str | None = None
    sent_on: str | None = None
    sort_order: int | None = None


class CardDraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = ""
    campaign_item_id: str | None = None
    person_id: str | None = None
    household_id: str | None = None
    signer_group_id: str | None = None
    photo_media_asset_id: str | None = None
    media_asset_id: str | None = None
    photo_layout: str = "none"
    photo_caption: str = ""
    occasion_type: str = "holiday"
    template: str = "holiday-classic"
    to_addrs: list[str] | None = None
    subject: str = ""
    title: str = ""
    subtitle: str = ""
    salutation: str = ""
    paragraphs: list[str] = Field(default_factory=list)
    closing: str = "Warmly,"
    include_signature_image: bool = True
    footer_style: str = "personal"


class CardDraftUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str | None = None
    campaign_item_id: str | None = None
    person_id: str | None = None
    household_id: str | None = None
    signer_group_id: str | None = None
    photo_media_asset_id: str | None = None
    media_asset_id: str | None = None
    photo_layout: str | None = None
    photo_caption: str | None = None
    occasion_type: str | None = None
    template: str | None = None
    to_addrs: list[str] | None = None
    subject: str | None = None
    title: str | None = None
    subtitle: str | None = None
    salutation: str | None = None
    paragraphs: list[str] | None = None
    closing: str | None = None
    include_signature_image: bool | None = None
    footer_style: str | None = None


class SignerCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(..., min_length=1, max_length=255)
    signature_name: str = Field(default="", max_length=255)
    email: str = Field(default="", max_length=320)
    title: str = Field(default="", max_length=255)
    signature_media_asset_id: str | None = None
    footer_lines: list[str] = Field(default_factory=list)
    footer_links: list[Any] = Field(default_factory=list)


class SignerUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=1, max_length=255)
    signature_name: str | None = Field(default=None, max_length=255)
    email: str | None = Field(default=None, max_length=320)
    title: str | None = Field(default=None, max_length=255)
    signature_media_asset_id: str | None = None
    footer_lines: list[str] | None = None
    footer_links: list[Any] | None = None


class SignerGroupCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    slug: str = Field(default="", max_length=128)
    closing_default: str = Field(default="Warmly,", max_length=255)
    non_signing_names: list[str] = Field(default_factory=list)
    footer_style: str = Field(default="personal", max_length=64)
    footer_name: str = Field(default="", max_length=255)
    footer_lines: list[str] = Field(default_factory=list)
    footer_links: list[Any] = Field(default_factory=list)
    style_notes_md: str = ""
    is_default: bool = False
    member_signer_ids: list[str] = Field(default_factory=list)


class SignerGroupUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    slug: str | None = Field(default=None, max_length=128)
    closing_default: str | None = Field(default=None, max_length=255)
    non_signing_names: list[str] | None = None
    footer_style: str | None = Field(default=None, max_length=64)
    footer_name: str | None = Field(default=None, max_length=255)
    footer_lines: list[str] | None = None
    footer_links: list[Any] | None = None
    style_notes_md: str | None = None
    is_default: bool | None = None
    member_signer_ids: list[str] | None = None


class SignerGroupMembersReorder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    member_signer_ids: list[str] = Field(default_factory=list)


class MediaAssetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alt_text: str | None = None
    caption: str | None = None


class InteractionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interaction_type: str = Field(..., min_length=1, max_length=32)
    direction: str = Field(default="outbound", max_length=16)
    subject: str = ""
    summary: str = ""
    occurred_at: datetime | None = None
    person_id: str | None = None
    household_id: str | None = None
    participant_person_ids: list[str] = Field(default_factory=list)


class WorkspaceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    from_name: str | None = None
    from_email: str | None = None
    default_bcc_email: str | None = None
    location: str | None = None
    default_footer_key: str | None = None
    writing_style_md: str | None = None


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    draft_id: str | None = None
    note: dict[str, Any] | None = None
    from_email: str | None = None
    signer_group_id: str | None = None
    photo_media_asset_id: str | None = None
    media_asset_id: str | None = None
    photo_layout: str | None = None
    photo_caption: str | None = None
    omit_private_footer: bool = False
    template: str | None = None
    subject: str | None = None
    title: str | None = None
    subtitle: str | None = None
    salutation: str | None = None
    paragraphs: list[str] | str | None = None
    closing: str | None = None
    include_signature_image: bool | None = None
    footer_style: str | None = None


class SendOrScheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft_id: str | None = None
    person_id: str | None = None
    household_id: str | None = None
    signer_group_id: str | None = None
    photo_media_asset_id: str | None = None
    media_asset_id: str | None = None
    photo_layout: str | None = None
    photo_caption: str | None = None
    omit_private_footer: bool = False
    mode: str = "live"
    send_at: str | None = None
    to: str | None = None
    to_addrs: list[str] | None = None
    bcc: list[str] | str | None = None
    from_email: str | None = None
    from_name: str | None = None
    credential_id: str | None = None
    note: dict[str, Any] | None = None


class LLMBackendCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    driver_type: str = Field(..., min_length=1, max_length=64)
    model: str = Field(default="", max_length=255)
    base_url: str = Field(default="", max_length=2048)
    api_key: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    is_default: bool = False
    enabled: bool = True


class LLMBackendUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    driver_type: str | None = Field(default=None, min_length=1, max_length=64)
    model: str | None = Field(default=None, max_length=255)
    base_url: str | None = Field(default=None, max_length=2048)
    api_key: str | None = None
    clear_api_key: bool = False
    config: dict[str, Any] | None = None
    is_default: bool | None = None
    enabled: bool | None = None


class WritingStyleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    writing_style_md: str = ""


class SignerGroupStyleNotesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    style_notes_md: str = ""


class GenerationJobCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    llm_backend_id: str | None = None
    card_draft_id: str | None = None
    person_id: str | None = None
    household_id: str | None = None
    signer_group_id: str | None = None
    occasion_type: str = Field(default="personal", max_length=64)
    approved_context: str = Field(default="", max_length=20000)
    private_context: str = Field(default="", max_length=20000)
    include_writing_style: bool = True
    user_guidance: str = Field(default="", max_length=4000)
    timeout_seconds: int = Field(default=60, ge=1, le=300)


class ApplyGenerationVariantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    variant_index: int = Field(..., ge=0, le=10)
    card_draft_id: str | None = None
    person_id: str | None = None
    household_id: str | None = None
    signer_group_id: str | None = None
    template: str | None = None


class RenderPngRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    size: str = Field(default=png_renderer_mod.DEFAULT_PNG_SIZE, max_length=32)
    omit_private_footer: bool = True
    timeout_seconds: float = Field(
        default=png_renderer_mod.DEFAULT_PNG_TIMEOUT_SECONDS,
        ge=0.2,
        le=120.0,
    )


class ShareAssistLogRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    card_draft_id: str | None = None
    media_asset_id: str | None = None
    platform: str = Field(..., min_length=1, max_length=32)
    caption: str = Field(default="", max_length=10000)
    recipient_person_ids: list[str] = Field(default_factory=list)
    summary: str = Field(default="", max_length=2000)
    occurred_at: datetime | None = None


class LinkedInConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    redirect_uri: str | None = Field(default=None, max_length=2048)
    scope: str | None = Field(default=None, max_length=512)


class LinkedInCallbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=2048)
    state: str = Field(..., min_length=1, max_length=512)
    redirect_uri: str | None = Field(default=None, max_length=2048)


class LinkedInPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    card_draft_id: str = Field(..., min_length=1, max_length=128)
    media_asset_id: str | None = Field(default=None, max_length=128)
    caption: str = Field(..., min_length=1, max_length=3000)
    visibility: str = Field(default="connections", max_length=32)
    recipient_person_ids: list[str] = Field(default_factory=list)
    confirm_publish: bool = False
    timeout_seconds: int = Field(default=30, ge=1, le=120)


class InviteCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(default="", max_length=320)
    workspace_id: str | None = Field(default=None, max_length=128)
    role: str = Field(default="owner", max_length=32)
    max_uses: int = Field(default=1, ge=1, le=1000)
    expires_in_hours: int | None = Field(default=None, ge=1, le=8760)
    note: str = Field(default="", max_length=1000)


class WorkspaceQuotaUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str = Field(..., min_length=1, max_length=64)
    max_requests: int = Field(..., ge=0, le=1000000)
    window_seconds: int = Field(default=3600, ge=1, le=2592000)


class WorkspaceMemberUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str | None = Field(default=None, max_length=32)
    status: str | None = Field(default=None, max_length=32)


class SMTPCredentialUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = Field(..., min_length=1, max_length=255)
    port: int = Field(default=587, ge=1, le=65535)
    username: str = Field(..., min_length=1, max_length=320)
    password: str = Field(..., min_length=1, max_length=1024)
    tls_mode: str = Field(default="starttls", max_length=32)
    label: str = Field(default="Workspace SMTP", max_length=255)


class GmailConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    redirect_uri: str | None = Field(default=None, max_length=2048)
    scope: str | None = Field(default=None, max_length=512)


class GmailCallbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=2048)
    state: str = Field(..., min_length=1, max_length=512)
    redirect_uri: str | None = Field(default=None, max_length=2048)


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------


def create_app(
    *,
    engine: Engine | None = None,
    data_dir: Path | str | None = None,
    media_store: MediaStoreAdapter | None = None,
    mail_transport: MailTransportAdapter | None = None,
    auth_adapter: AuthAdapter | None = None,
    job_registry: JobRegistry | None = None,
    job_runner: AsyncJobRunner | None = None,
    start_embedded_worker: bool = True,
    worker_lock_path: Path | str | None = None,
    templates_dir: Path = cfg_mod.TEMPLATES_DIR,
    assets_dir: Path = cfg_mod.ASSETS_DIR,
    static_dist_dir: Path | str | None = None,
    sse_poll_interval: float = 0.25,
    max_xlsx_bytes: int = MAX_XLSX_UPLOAD_BYTES,
    max_media_upload_bytes: int = media_pipeline.DEFAULT_MAX_RAW_UPLOAD_BYTES,
    photo_max_bytes: int = media_pipeline.DEFAULT_PHOTO_MAX_BYTES,
    signature_max_bytes: int = media_pipeline.DEFAULT_SIGNATURE_MAX_BYTES,
    key_ring: crypto_mod.KeyRing | None = None,
    key_ring_loader: Callable[[], crypto_mod.KeyRing] | None = None,
    perennote_mode: str | None = None,
    net_guard_resolver: Callable[..., list[Any]] | None = None,
    llm_http_transport: httpx.AsyncBaseTransport | None = None,
    llm_cli_executables: Mapping[str, str] | None = None,
    llm_pre_enqueue_hook: GenerationRateCapHook | None = None,
    png_renderer: png_renderer_mod.IsolatedPngRenderer | None = None,
    social_registry: social_mod.SocialAdapterRegistry | None = None,
    linkedin_config: social_mod.LinkedInOAuthConfig | None = None,
    linkedin_http_transport: httpx.AsyncBaseTransport | None = None,
    oauth_state_store: social_mod.OAuthStateStore | None = None,
    social_credential_auth_hook: Callable[[AuthContext], None] | None = None,
    gmail_config: GmailOAuthConfig | None = None,
    gmail_oauth_http_transport: httpx.AsyncBaseTransport | None = None,
    gmail_send_http_transport: httpx.BaseTransport | None = None,
    mail_rate_limit_hook: Callable[[WorkspaceScopedSession, AuthContext], None] | None = None,
) -> FastAPI:
    """Create and wire the Perennote v1.0.0 FastAPI ASGI application."""
    effective_mode = resolve_perennote_mode(perennote_mode)
    is_hosted_mode = effective_mode == "hosted"
    # In hosted mode, disable the embedded solo web-process job loop; standalone perennote-worker runs jobs.
    effective_start_embedded_worker = False if is_hosted_mode else bool(start_embedded_worker)

    paths = cfg_mod.PerennotePaths.from_data_dir(
        data_dir,
        templates_dir=templates_dir,
        assets_dir=assets_dir,
    )
    resolved_engine = engine or create_db_engine(resolve_database_url(data_dir=paths.data_dir))
    resolved_media_store: MediaStoreAdapter = (
        media_store
        if media_store is not None
        else (
            build_media_store_from_env(data_dir=paths.data_dir, mode="hosted")
            if is_hosted_mode
            else LocalMediaStoreAdapter(paths.data_dir / "media")
        )
    )
    resolved_gmail_config = (
        gmail_config if gmail_config is not None else GmailOAuthConfig.from_env()
    )
    resolved_mail_transport: MailTransportAdapter = (
        mail_transport
        if mail_transport is not None
        else (
            build_mail_transport_from_env(
                media_store=resolved_media_store,
                key_ring=key_ring,
                key_ring_loader=key_ring_loader,
                mode="hosted",
                gmail_config=resolved_gmail_config,
                gmail_http_transport=gmail_send_http_transport,
                smtp_resolver=net_guard_resolver,
            )
            if is_hosted_mode
            else SMTPMailTransportAdapter(
                media_store=resolved_media_store,
                key_ring=key_ring,
                key_ring_loader=key_ring_loader,
            )
        )
    )
    resolved_auth: AuthAdapter = (
        auth_adapter
        if auth_adapter is not None
        else build_auth_adapter_from_env(resolved_engine, mode=perennote_mode)
    )
    resolved_registry = job_registry or JobRegistry()
    resolved_png_renderer = png_renderer or png_renderer_mod.IsolatedPngRenderer()
    resolved_linkedin_config = (
        linkedin_config
        if linkedin_config is not None
        else social_mod.LinkedInOAuthConfig.from_env()
    )
    resolved_social_registry = social_registry or social_mod.SocialAdapterRegistry()
    if resolved_social_registry.get(social_mod.LINKEDIN_PROVIDER_ID) is None:
        resolved_social_registry.register(
            social_mod.LinkedInPublisher(
                resolved_linkedin_config,
                transport=linkedin_http_transport,
            )
        )
    resolved_oauth_state_store = oauth_state_store or social_mod.OAuthStateStore()

    hosted_defaults = resolve_default_rate_limits_from_env()
    default_llm_max, default_llm_win = hosted_defaults[RATE_LIMIT_CATEGORY_LLM]
    default_mail_max, default_mail_win = hosted_defaults[RATE_LIMIT_CATEGORY_MAIL]

    resolved_llm_pre_enqueue_hook = llm_pre_enqueue_hook
    if resolved_llm_pre_enqueue_hook is None and is_hosted_mode:
        resolved_llm_pre_enqueue_hook = build_llm_rate_cap_hook(
            default_max_requests=default_llm_max,
            default_window_seconds=default_llm_win,
        )

    def _default_mail_rate_limit_hook(
        session: WorkspaceScopedSession,
        ctx: AuthContext,
    ) -> None:
        if is_hosted_mode:
            enforce_workspace_rate_limit(
                session,
                category=RATE_LIMIT_CATEGORY_MAIL,
                actor_user_id=ctx.user_id,
                default_max_requests=default_mail_max,
                default_window_seconds=default_mail_win,
            )
        else:
            enforce_workspace_rate_limit(
                session,
                category=RATE_LIMIT_CATEGORY_MAIL,
                actor_user_id=ctx.user_id,
                default_max_requests=None,
            )

    resolved_mail_rate_limit_hook = (
        mail_rate_limit_hook if mail_rate_limit_hook is not None else _default_mail_rate_limit_hook
    )

    if resolved_registry.get_generation() is None:
        register_generation_job_handler(
            resolved_registry,
            key_ring=key_ring,
            key_ring_loader=key_ring_loader,
            mode=perennote_mode,
            resolver=net_guard_resolver,
            transport=llm_http_transport,
            executable_overrides=llm_cli_executables,
        )
    if resolved_registry.get_background(CARD_PNG_RENDER_JOB_TYPE) is None:
        register_card_png_render_handler(
            resolved_registry,
            media_store=resolved_media_store,
            paths=paths,
            renderer=resolved_png_renderer,
        )
    if resolved_registry.get_background(LINKEDIN_PUBLISH_JOB_TYPE) is None:
        register_linkedin_publish_handler(
            resolved_registry,
            media_store=resolved_media_store,
            social_registry=resolved_social_registry,
            key_ring=key_ring,
            key_ring_loader=key_ring_loader,
        )

    def _resolve_key_ring() -> crypto_mod.KeyRing:
        if key_ring is not None:
            return key_ring
        if key_ring_loader is not None:
            return key_ring_loader()
        try:
            return crypto_mod.load_master_keyring()
        except crypto_mod.CryptoError as exc:
            raise HTTPException(
                status_code=503,
                detail=f"Master encryption key unavailable: {exc}",
            ) from None

    def _current_mode() -> str:
        return resolve_perennote_mode(perennote_mode)

    def _local_cli_allowed() -> bool:
        return llm_providers.is_local_cli_allowed(mode=perennote_mode)

    def _llm_capabilities_for_session(session: WorkspaceScopedSession) -> dict[str, Any]:
        backends = list(
            session.scalars(
                select(LLMBackend).order_by(
                    LLMBackend.is_default.desc(),
                    LLMBackend.name.asc(),
                    LLMBackend.created_at.asc(),
                )
            ).all()
        )
        enabled_backends = [b for b in backends if b.enabled]
        default_backend = next((b for b in enabled_backends if b.is_default), None)
        if default_backend is None and len(enabled_backends) == 1:
            default_backend = enabled_backends[0]
        mode_val = _current_mode() or "unconfigured"
        return {
            "mode": mode_val,
            "local_cli_allowed": _local_cli_allowed(),
            "configured_backend_count": len(backends),
            "enabled_backend_count": len(enabled_backends),
            "default_backend_id": default_backend.id if default_backend is not None else None,
            "supported_cli_drivers": sorted(llm_providers.LOCAL_CLI_DRIVERS),
            "supported_http_drivers": sorted(llm_providers.HTTP_API_DRIVERS),
        }

    effective_lock_path: Path | str | None = worker_lock_path
    if effective_lock_path is None and effective_start_embedded_worker:
        effective_lock_path = paths.data_dir / ".perennote-worker.lock"

    resolved_runner = job_runner or AsyncJobRunner(
        engine=resolved_engine,
        media_store=resolved_media_store,
        mail_transport=resolved_mail_transport,
        registry=resolved_registry,
        lock_path=effective_lock_path,
        enforce_solo_single_worker=not is_hosted_mode,
    )
    resolved_dist = Path(static_dist_dir) if static_dist_dir is not None else (cfg_mod.STATIC_DIR / "dist")
    poll_interval = max(0.01, float(sse_poll_interval))

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        detach_blob_hooks = attach_blob_cleanup_hooks(
            WorkspaceScopedSession,
            resolved_media_store,
        )
        try:
            if effective_start_embedded_worker:
                await resolved_runner.start()
            yield
        finally:
            if effective_start_embedded_worker:
                await resolved_runner.stop()
            detach_blob_hooks()

    app = FastAPI(title="Perennote", version="1.0.0", lifespan=lifespan)

    # Expose runtime collaborators on app.state for downstream milestones and tests.
    app.state.engine = resolved_engine
    app.state.paths = paths
    app.state.media_store = resolved_media_store
    app.state.mail_transport = resolved_mail_transport
    app.state.auth_adapter = resolved_auth
    app.state.job_registry = resolved_registry
    app.state.job_runner = resolved_runner
    app.state.start_embedded_worker = effective_start_embedded_worker
    app.state.static_dist_dir = resolved_dist
    app.state.llm_pre_enqueue_hook = resolved_llm_pre_enqueue_hook
    app.state.mail_rate_limit_hook = resolved_mail_rate_limit_hook
    app.state.png_renderer = resolved_png_renderer
    app.state.social_registry = resolved_social_registry
    app.state.oauth_state_store = resolved_oauth_state_store
    app.state.social_credential_auth_hook = social_credential_auth_hook
    app.state.gmail_config = resolved_gmail_config

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Callable[..., Any]) -> Response:
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            ctype = (response.headers.get("content-type") or "").lower()
            if "text/event-stream" in ctype:
                response.headers["Cache-Control"] = "no-cache"
                response.headers["X-Accel-Buffering"] = "no"
            elif "cache-control" not in response.headers:
                response.headers["Cache-Control"] = "no-store"
        return response

    def get_auth_context(request: Request) -> AuthContext:
        ctx = resolved_auth.authenticate(request)
        resolved_auth.validate_csrf(request, ctx)
        return ctx

    def get_workspace_session(
        ctx: AuthContext = Depends(get_auth_context),
    ) -> Iterator[WorkspaceScopedSession]:
        with open_workspace_session(resolved_engine, ctx.workspace_id) as session:
            yield session

    app.state.get_auth_context = get_auth_context
    app.state.get_workspace_session = get_workspace_session

    # -----------------------------------------------------------------------
    # Health, auth, workspace config, templates, preview
    # -----------------------------------------------------------------------

    @app.get("/api/health")
    def api_health() -> dict[str, Any]:
        return {
            "ok": True,
            "version": "1.0.0",
            "mode": _current_mode() or "unconfigured",
        }

    @app.get("/api/auth/login", response_model=None)
    async def api_auth_login(
        request: Request,
        response: Response,
        invite_code: str | None = Query(default=None),
        redirect: bool = Query(default=True),
    ) -> Response | dict[str, Any]:
        if not isinstance(resolved_auth, OIDCAuthAdapter):
            raise HTTPException(
                status_code=403,
                detail="OIDC login is available only when PERENNOTE_MODE=hosted.",
            )
        wants_json = (not redirect) or (
            "application/json" in (request.headers.get("accept") or "").lower()
            and "text/html" not in (request.headers.get("accept") or "").lower()
        )
        if wants_json:
            return await resolved_auth.start_login(
                request,
                response,
                invite_code=invite_code,
            )
        redir_response = RedirectResponse(url="/", status_code=302)
        login_info = await resolved_auth.start_login(
            request,
            redir_response,
            invite_code=invite_code,
        )
        redir_response.headers["location"] = login_info["authorize_url"]
        return redir_response

    @app.get("/api/auth/callback")
    async def api_auth_callback(
        request: Request,
        response: Response,
        code: str = Query(default=""),
        state: str = Query(default=""),
        invite_code: str | None = Query(default=None),
        error: str = Query(default=""),
        error_description: str = Query(default=""),
    ) -> dict[str, Any]:
        if not isinstance(resolved_auth, OIDCAuthAdapter):
            raise HTTPException(
                status_code=403,
                detail="OIDC callback is available only when PERENNOTE_MODE=hosted.",
            )
        ctx = await resolved_auth.complete_callback(
            request,
            response,
            code=code,
            state=state,
            invite_code=invite_code,
            error=error,
            error_description=error_description,
        )
        return {
            "ok": True,
            "workspace_id": ctx.workspace_id,
            "user_id": ctx.user_id,
            "email": ctx.email,
            "role": ctx.role,
            "is_instance_admin": ctx.is_instance_admin,
            "auth_method": ctx.auth_method,
        }

    @app.post("/api/auth/logout")
    def api_auth_logout(
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        resolved_auth.validate_csrf(request)
        if isinstance(resolved_auth, OIDCAuthAdapter):
            resolved_auth.logout(response)
        else:
            response.delete_cookie(key="perennote_csrf", path="/")
        return {"ok": True}

    @app.get("/api/auth/me")
    def api_auth_me(
        request: Request,
        response: Response,
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        secure = request.url.scheme == "https" or (
            (request.headers.get("x-forwarded-proto") or "").strip().lower() == "https"
        )
        csrf_token = issue_csrf_cookie(response, secure=secure)
        return {
            "workspace_id": ctx.workspace_id,
            "user_id": ctx.user_id,
            "email": ctx.email,
            "role": ctx.role,
            "is_instance_admin": ctx.is_instance_admin,
            "auth_method": ctx.auth_method,
            "csrf_token": csrf_token,
        }

    @app.get("/api/config")
    def api_config(
        request: Request,
        response: Response,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        ws = session.scalars(select(Workspace).where(Workspace.id == ctx.workspace_id)).first()
        profile = _workspace_profile_dict(ws, cfg_mod.load_profile(paths))
        location = str(profile.get("location") or "")
        smtp_count = session.scalar(
            select(func.count(WorkspaceCredential.id)).where(WorkspaceCredential.purpose == "smtp")
        )
        llm_caps = _llm_capabilities_for_session(session)
        people_count = session.scalar(select(func.count(Person.id))) or 0
        households_count = session.scalar(select(func.count(Household.id))) or 0
        campaigns_count = session.scalar(select(func.count(Campaign.id))) or 0

        secure = request.url.scheme == "https" or (
            (request.headers.get("x-forwarded-proto") or "").strip().lower() == "https"
        )
        csrf_token = issue_csrf_cookie(response, secure=secure)
        return {
            "workspace_id": ctx.workspace_id,
            "workspace_name": ws.name if ws is not None else "Personal",
            "from_email": profile.get("from_email", ""),
            "from_name": profile.get("from_name", ""),
            "default_bcc_email": profile.get("default_bcc_email", ""),
            "location": location,
            "default_footer": profile.get("default_footer", "personal"),
            "writing_style_md": ws.writing_style_md if ws is not None else "",
            "smtp_configured": bool(smtp_count),
            "mode": llm_caps["mode"],
            "local_cli_allowed": llm_caps["local_cli_allowed"],
            "llm_backend_count": int(llm_caps["enabled_backend_count"]),
            "llm_default_backend_id": llm_caps["default_backend_id"],
            "llm_capabilities": llm_caps,
            "authenticated_user": ctx.user_id,
            "role": ctx.role,
            "csrf_token": csrf_token,
            "current_month_year": mailer.current_month_year(),
            "categories": mailer.CATEGORIES,
            "templates": mailer.load_templates(paths.templates_dir, location=location),
            "summary": {
                "people": int(people_count),
                "households": int(households_count),
                "campaigns": int(campaigns_count),
            },
        }

    @app.patch("/api/workspace")
    def api_update_workspace(
        payload: WorkspaceUpdate,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to modify workspace settings.")
        ws = session.scalars(select(Workspace).where(Workspace.id == ctx.workspace_id)).first()
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        updates = payload.model_dump(exclude_unset=True)
        if "writing_style_md" in updates and updates["writing_style_md"] is not None:
            if len(str(updates["writing_style_md"]).encode("utf-8")) > MAX_WRITING_STYLE_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"Writing-style profile exceeds maximum size ({MAX_WRITING_STYLE_BYTES} bytes).",
                )
        for field_name, val in updates.items():
            setattr(ws, field_name, val)
        ws.updated_at = utc_now()
        _handle_db_commit(session)
        return {
            "workspace": {
                "id": ws.id,
                "name": ws.name,
                "slug": ws.slug,
                "from_name": ws.from_name,
                "from_email": ws.from_email,
                "default_bcc_email": ws.default_bcc_email,
                "location": ws.location,
                "default_footer_key": ws.default_footer_key,
                "writing_style_md": ws.writing_style_md,
            }
        }

    @app.get("/api/templates")
    def api_templates(
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        ws = session.scalars(select(Workspace).where(Workspace.id == ctx.workspace_id)).first()
        location = ws.location if ws is not None else ""
        return {
            "categories": mailer.CATEGORIES,
            "templates": mailer.load_templates(paths.templates_dir, location=location),
        }

    def _resolve_photo_asset_id_alias(
        photo_media_asset_id: str | None,
        media_asset_id: str | None,
        *,
        photo_set: bool = True,
        media_set: bool = True,
    ) -> tuple[bool, str | None]:
        if photo_set and media_set:
            if (
                photo_media_asset_id is not None
                and media_asset_id is not None
                and photo_media_asset_id != media_asset_id
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Conflicting photo_media_asset_id and media_asset_id values provided.",
                )
            return True, photo_media_asset_id if photo_media_asset_id is not None else media_asset_id
        if photo_set:
            return True, photo_media_asset_id
        if media_set:
            return True, media_asset_id
        return False, None

    def _validate_workspace_signer_group(
        session: WorkspaceScopedSession,
        signer_group_id: str | None,
    ) -> SignerGroup | None:
        if not signer_group_id:
            return None
        group = session.scalars(select(SignerGroup).where(SignerGroup.id == signer_group_id)).first()
        if group is None:
            raise HTTPException(status_code=404, detail="Signer group not found in workspace.")
        return group

    def _validate_workspace_media_asset(
        session: WorkspaceScopedSession,
        media_asset_id: str | None,
    ) -> MediaAsset | None:
        if not media_asset_id:
            return None
        asset = session.scalars(select(MediaAsset).where(MediaAsset.id == media_asset_id)).first()
        if asset is None:
            raise HTTPException(status_code=404, detail="Media asset not found in workspace.")
        return asset

    def _load_signer_group_members_map(
        session: WorkspaceScopedSession,
        group_ids: list[str],
    ) -> dict[str, list[tuple[SignerGroupMember, Signer | None]]]:
        members_map: dict[str, list[tuple[SignerGroupMember, Signer | None]]] = {
            gid: [] for gid in group_ids
        }
        if not group_ids:
            return members_map
        rows = list(
            session.scalars(
                select(SignerGroupMember)
                .where(SignerGroupMember.signer_group_id.in_(group_ids))
                .order_by(SignerGroupMember.position.asc(), SignerGroupMember.id.asc())
            ).all()
        )
        sids = {r.signer_id for r in rows}
        signers_by_id = (
            {s.id: s for s in session.scalars(select(Signer).where(Signer.id.in_(sids))).all()}
            if sids
            else {}
        )
        for row in rows:
            members_map.setdefault(row.signer_group_id, []).append(
                (row, signers_by_id.get(row.signer_id))
            )
        return members_map

    def _replace_signer_group_members(
        session: WorkspaceScopedSession,
        group_id: str,
        member_signer_ids: list[str],
    ) -> list[tuple[SignerGroupMember, Signer | None]]:
        cleaned_ids = [str(sid).strip() for sid in member_signer_ids if str(sid).strip()]
        if len(cleaned_ids) != len(set(cleaned_ids)):
            raise HTTPException(
                status_code=409,
                detail="Duplicate signer_id in signer group members is not allowed.",
            )
        signers_by_id: dict[str, Signer] = {}
        if cleaned_ids:
            found = list(
                session.scalars(select(Signer).where(Signer.id.in_(cleaned_ids))).all()
            )
            signers_by_id = {s.id: s for s in found}
            if len(signers_by_id) != len(cleaned_ids):
                raise HTTPException(
                    status_code=404,
                    detail="One or more member_signer_ids were not found in workspace.",
                )
        session.execute(
            delete(SignerGroupMember).where(SignerGroupMember.signer_group_id == group_id)
        )
        session.flush()
        now = utc_now()
        created: list[tuple[SignerGroupMember, Signer | None]] = []
        for idx, sid in enumerate(cleaned_ids):
            member = SignerGroupMember(
                workspace_id=session.workspace_id,
                signer_group_id=group_id,
                signer_id=sid,
                position=idx,
                created_at=now,
            )
            session.add(member)
            created.append((member, signers_by_id.get(sid)))
        session.flush()
        return created

    @app.post("/api/preview")
    def api_preview(
        payload: PreviewRequest,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        ws = session.scalars(select(Workspace).where(Workspace.id == ctx.workspace_id)).first()
        profile = _workspace_profile_dict(ws, cfg_mod.load_profile(paths))
        location = str(profile.get("location") or "")
        raw_data = payload.model_dump(exclude_none=True)

        draft: CardDraft | None = None
        if payload.draft_id:
            draft = session.scalars(select(CardDraft).where(CardDraft.id == payload.draft_id)).first()
            if draft is None:
                raise HTTPException(status_code=404, detail="Card draft not found.")

        if isinstance(raw_data.get("note"), dict):
            note_payload = dict(raw_data["note"])
        elif draft is not None:
            note_payload = {
                "slug": draft.slug,
                "template": draft.template,
                "subject": draft.subject,
                "title": draft.title,
                "subtitle": draft.subtitle,
                "salutation": draft.salutation,
                "paragraphs": _parse_json_list(draft.paragraphs_json),
                "closing": draft.closing,
                "include_signature_image": bool(draft.include_signature_image),
                "footer_style": draft.footer_style,
            }
            for key in (
                "slug",
                "template",
                "subject",
                "title",
                "subtitle",
                "salutation",
                "paragraphs",
                "closing",
                "include_signature_image",
                "footer_style",
            ):
                if key in raw_data:
                    note_payload[key] = raw_data[key]
        else:
            note_payload = raw_data

        signer_group_id = (
            payload.signer_group_id
            if payload.signer_group_id is not None
            else (
                note_payload.get("signer_group_id")
                if "signer_group_id" in note_payload
                else (draft.signer_group_id if draft is not None else None)
            )
        )
        raw_photo_id = (
            payload.photo_media_asset_id
            if payload.photo_media_asset_id is not None
            else (
                payload.media_asset_id
                if payload.media_asset_id is not None
                else (
                    note_payload.get("photo_media_asset_id")
                    if "photo_media_asset_id" in note_payload
                    else (
                        note_payload.get("media_asset_id")
                        if "media_asset_id" in note_payload
                        else (draft.photo_media_asset_id if draft is not None else None)
                    )
                )
            )
        )
        photo_layout = (
            payload.photo_layout
            if payload.photo_layout is not None
            else (
                note_payload.get("photo_layout")
                if "photo_layout" in note_payload
                else (draft.photo_layout if draft is not None else "none")
            )
        )
        photo_caption = (
            payload.photo_caption
            if payload.photo_caption is not None
            else (
                note_payload.get("photo_caption")
                if "photo_caption" in note_payload
                else (draft.photo_caption if draft is not None else "")
            )
        )

        if signer_group_id:
            _validate_workspace_signer_group(session, str(signer_group_id))
        if raw_photo_id:
            _validate_workspace_media_asset(session, str(raw_photo_id))

        try:
            clean_layout = card_renderer.validate_photo_layout(str(photo_layout or "none"))
            note = mailer.normalize_note(
                note_payload,
                validate_slug_strict=False,
                default_footer=str(profile.get("default_footer") or "personal"),
            )
            template = mailer.get_template(
                note["template"],
                paths.templates_dir,
                location=location,
            )
            from_email = str(raw_data.get("from_email") or profile.get("from_email") or "").strip()
            signer_group_data = (
                card_renderer.load_signer_group_render_data(
                    session,
                    str(signer_group_id),
                    resolved_media_store,
                )
                if signer_group_id
                else None
            )
            photo_data = (
                card_renderer.load_photo_render_data(
                    session,
                    str(raw_photo_id),
                    resolved_media_store,
                    caption_override=str(photo_caption or ""),
                )
                if raw_photo_id and clean_layout != "none"
                else None
            )
            return card_renderer.render_card_preview(
                note,
                template,
                profile,
                signer_group=signer_group_data,
                photo=photo_data,
                photo_layout=clean_layout,
                photo_caption=str(photo_caption or ""),
                from_email=from_email,
                assets_dir=paths.assets_dir,
                omit_private_footer=bool(payload.omit_private_footer),
            )
        except card_renderer.UnsafeUrlError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except (FileNotFoundError, BlobNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    # -----------------------------------------------------------------------
    # Signers, SignerGroups, and MediaAssets
    # -----------------------------------------------------------------------

    @app.get("/api/signers")
    def api_list_signers(
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        rows = list(
            session.scalars(select(Signer).order_by(Signer.display_name.asc(), Signer.id.asc())).all()
        )
        return {"signers": [_serialize_signer(s) for s in rows]}

    @app.post("/api/signers", status_code=201)
    def api_create_signer(
        payload: SignerCreate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        if payload.signature_media_asset_id:
            _validate_workspace_media_asset(session, payload.signature_media_asset_id)
        try:
            validated_links = card_renderer.validate_footer_links(
                payload.footer_links,
                field_name="footer_links",
                allow_from_email_placeholder=True,
            )
        except card_renderer.UnsafeUrlError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        now = utc_now()
        signer = Signer(
            workspace_id=session.workspace_id,
            display_name=payload.display_name.strip(),
            signature_name=payload.signature_name.strip(),
            email=payload.email.strip(),
            title=payload.title.strip(),
            signature_media_asset_id=payload.signature_media_asset_id,
            footer_lines_json=json.dumps(
                [str(line).strip() for line in payload.footer_lines if str(line).strip()],
                ensure_ascii=False,
            ),
            footer_links_json=json.dumps(validated_links, ensure_ascii=False),
            created_at=now,
            updated_at=now,
        )
        session.add(signer)
        _handle_db_commit(session)
        return {"signer": _serialize_signer(signer)}

    @app.get("/api/signers/{signer_id}")
    def api_get_signer(
        signer_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        signer = session.scalars(select(Signer).where(Signer.id == signer_id)).first()
        if signer is None:
            raise HTTPException(status_code=404, detail="Signer not found.")
        return {"signer": _serialize_signer(signer)}

    @app.patch("/api/signers/{signer_id}")
    @app.put("/api/signers/{signer_id}")
    def api_update_signer(
        signer_id: str,
        payload: SignerUpdate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        signer = session.scalars(select(Signer).where(Signer.id == signer_id)).first()
        if signer is None:
            raise HTTPException(status_code=404, detail="Signer not found.")
        updates = payload.model_dump(exclude_unset=True)
        if "signature_media_asset_id" in updates and updates["signature_media_asset_id"]:
            _validate_workspace_media_asset(session, updates["signature_media_asset_id"])
        if "footer_links" in updates:
            try:
                validated_links = card_renderer.validate_footer_links(
                    updates["footer_links"],
                    field_name="footer_links",
                    allow_from_email_placeholder=True,
                )
            except card_renderer.UnsafeUrlError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
            signer.footer_links_json = json.dumps(validated_links, ensure_ascii=False)
            updates.pop("footer_links")
        if "footer_lines" in updates:
            signer.footer_lines_json = json.dumps(
                [str(line).strip() for line in (updates.pop("footer_lines") or []) if str(line).strip()],
                ensure_ascii=False,
            )
        for field_name, val in updates.items():
            setattr(signer, field_name, val.strip() if isinstance(val, str) else val)
        signer.updated_at = utc_now()
        _handle_db_commit(session)
        return {"signer": _serialize_signer(signer)}

    @app.delete("/api/signers/{signer_id}")
    def api_delete_signer(
        signer_id: str,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to delete signers.")
        signer = session.scalars(select(Signer).where(Signer.id == signer_id)).first()
        if signer is None:
            raise HTTPException(status_code=404, detail="Signer not found.")
        session.delete(signer)
        _handle_db_commit(session)
        return {"deleted": True, "id": signer_id}

    @app.get("/api/signer-groups")
    def api_list_signer_groups(
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        groups = list(
            session.scalars(
                select(SignerGroup).order_by(
                    SignerGroup.is_default.desc(), SignerGroup.name.asc(), SignerGroup.id.asc()
                )
            ).all()
        )
        members_map = _load_signer_group_members_map(session, [g.id for g in groups])
        return {
            "signer_groups": [
                _serialize_signer_group(g, members_map.get(g.id, [])) for g in groups
            ]
        }

    @app.post("/api/signer-groups", status_code=201)
    def api_create_signer_group(
        payload: SignerGroupCreate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        try:
            validated_links = card_renderer.validate_footer_links(
                payload.footer_links,
                field_name="footer_links",
                allow_from_email_placeholder=True,
            )
        except card_renderer.UnsafeUrlError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        now = utc_now()
        if payload.is_default:
            for existing in session.scalars(
                select(SignerGroup).where(SignerGroup.is_default.is_(True))
            ).all():
                existing.is_default = False
                existing.updated_at = now

        group = SignerGroup(
            workspace_id=session.workspace_id,
            name=payload.name.strip(),
            slug=payload.slug.strip(),
            closing_default=payload.closing_default.strip() or "Warmly,",
            non_signing_names_json=json.dumps(
                [str(n).strip() for n in payload.non_signing_names if str(n).strip()],
                ensure_ascii=False,
            ),
            footer_style=payload.footer_style.strip() or "personal",
            footer_name=payload.footer_name.strip(),
            footer_lines_json=json.dumps(
                [str(line).strip() for line in payload.footer_lines if str(line).strip()],
                ensure_ascii=False,
            ),
            footer_links_json=json.dumps(validated_links, ensure_ascii=False),
            style_notes_md=payload.style_notes_md,
            is_default=bool(payload.is_default),
            created_at=now,
            updated_at=now,
        )
        session.add(group)
        session.flush()

        members = _replace_signer_group_members(session, group.id, payload.member_signer_ids)
        _handle_db_commit(session)
        return {"signer_group": _serialize_signer_group(group, members)}

    @app.get("/api/signer-groups/{group_id}")
    def api_get_signer_group(
        group_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        group = session.scalars(select(SignerGroup).where(SignerGroup.id == group_id)).first()
        if group is None:
            raise HTTPException(status_code=404, detail="Signer group not found.")
        members_map = _load_signer_group_members_map(session, [group.id])
        return {"signer_group": _serialize_signer_group(group, members_map.get(group.id, []))}

    @app.patch("/api/signer-groups/{group_id}")
    @app.put("/api/signer-groups/{group_id}")
    def api_update_signer_group(
        group_id: str,
        payload: SignerGroupUpdate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        group = session.scalars(select(SignerGroup).where(SignerGroup.id == group_id)).first()
        if group is None:
            raise HTTPException(status_code=404, detail="Signer group not found.")
        updates = payload.model_dump(exclude_unset=True)
        now = utc_now()

        if "footer_links" in updates:
            try:
                validated_links = card_renderer.validate_footer_links(
                    updates["footer_links"],
                    field_name="footer_links",
                    allow_from_email_placeholder=True,
                )
            except card_renderer.UnsafeUrlError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
            group.footer_links_json = json.dumps(validated_links, ensure_ascii=False)
            updates.pop("footer_links")

        if "footer_lines" in updates:
            group.footer_lines_json = json.dumps(
                [str(line).strip() for line in (updates.pop("footer_lines") or []) if str(line).strip()],
                ensure_ascii=False,
            )
        if "non_signing_names" in updates:
            group.non_signing_names_json = json.dumps(
                [str(n).strip() for n in (updates.pop("non_signing_names") or []) if str(n).strip()],
                ensure_ascii=False,
            )

        member_signer_ids = updates.pop("member_signer_ids", None)
        if updates.get("is_default") is True:
            for existing in session.scalars(
                select(SignerGroup).where(
                    SignerGroup.id != group.id, SignerGroup.is_default.is_(True)
                )
            ).all():
                existing.is_default = False
                existing.updated_at = now

        for field_name, val in updates.items():
            if isinstance(val, str) and field_name != "style_notes_md":
                setattr(group, field_name, val.strip())
            else:
                setattr(group, field_name, val)
        group.updated_at = now

        if member_signer_ids is not None:
            members = _replace_signer_group_members(session, group.id, member_signer_ids)
        else:
            members = _load_signer_group_members_map(session, [group.id]).get(group.id, [])

        _handle_db_commit(session)
        return {"signer_group": _serialize_signer_group(group, members)}

    @app.put("/api/signer-groups/{group_id}/members")
    def api_reorder_signer_group_members(
        group_id: str,
        payload: SignerGroupMembersReorder,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        group = session.scalars(select(SignerGroup).where(SignerGroup.id == group_id)).first()
        if group is None:
            raise HTTPException(status_code=404, detail="Signer group not found.")
        members = _replace_signer_group_members(session, group.id, payload.member_signer_ids)
        group.updated_at = utc_now()
        _handle_db_commit(session)
        return {"signer_group": _serialize_signer_group(group, members)}

    @app.delete("/api/signer-groups/{group_id}")
    def api_delete_signer_group(
        group_id: str,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to delete signer groups.")
        group = session.scalars(select(SignerGroup).where(SignerGroup.id == group_id)).first()
        if group is None:
            raise HTTPException(status_code=404, detail="Signer group not found.")
        session.execute(
            delete(SignerGroupMember).where(SignerGroupMember.signer_group_id == group.id)
        )
        session.delete(group)
        _handle_db_commit(session)
        return {"deleted": True, "id": group_id}

    @app.get("/api/media")
    def api_list_media_assets(
        asset_kind: str = "",
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        stmt = select(MediaAsset).order_by(MediaAsset.created_at.desc(), MediaAsset.id.asc())
        if asset_kind.strip():
            stmt = stmt.where(MediaAsset.asset_kind == asset_kind.strip().lower())
        rows = list(session.scalars(stmt).all())
        return {"media_assets": [_serialize_media_asset(a) for a in rows]}

    @app.post("/api/media", status_code=201)
    async def api_upload_media_asset(
        file: UploadFile = File(...),
        asset_kind: str = Form("photo"),
        alt_text: str = Form(""),
        caption: str = Form(""),
        crop_x: float | None = Form(None),
        crop_y: float | None = Form(None),
        crop_w: float | None = Form(None),
        crop_h: float | None = Form(None),
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        try:
            raw_buf = await media_pipeline.read_upload_bounded_async(
                file,
                max_bytes=max_media_upload_bytes,
            )
        except media_pipeline.MediaPipelineError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None

        asset_id = new_id()
        orig_name = Path(file.filename or "").name[:255]

        def _process_and_store() -> dict[str, Any]:
            blob_key: str | None = None
            try:
                blob_key, sanitized = media_pipeline.ingest_media_blob(
                    resolved_media_store,
                    ctx.workspace_id,
                    raw_buf,
                    asset_kind=asset_kind,
                    asset_id=asset_id,
                    max_raw_bytes=max_media_upload_bytes,
                    photo_max_bytes=photo_max_bytes,
                    signature_max_bytes=signature_max_bytes,
                    crop_x=crop_x,
                    crop_y=crop_y,
                    crop_w=crop_w,
                    crop_h=crop_h,
                )
            except media_pipeline.MediaPipelineError as exc:
                raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
            finally:
                raw_buf.clear()

            now = utc_now()
            try:
                with open_workspace_session(resolved_engine, ctx.workspace_id) as session:
                    asset = MediaAsset(
                        id=asset_id,
                        workspace_id=session.workspace_id,
                        asset_kind=sanitized.asset_kind,
                        blob_key=blob_key,
                        content_type=sanitized.content_type,
                        byte_size=sanitized.byte_size,
                        width=sanitized.width,
                        height=sanitized.height,
                        sha256=sanitized.sha256,
                        original_filename=orig_name,
                        alt_text=alt_text.strip(),
                        caption=caption.strip(),
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(asset)
                    _handle_db_commit(session)
                    return {"media_asset": _serialize_media_asset(asset)}
            except Exception:
                if blob_key:
                    try:
                        resolved_media_store.delete_blob(ctx.workspace_id, blob_key)
                    except Exception:
                        pass
                raise

        return await asyncio.to_thread(_process_and_store)

    @app.get("/api/media/{media_id}")
    def api_get_media_content(
        media_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> Response:
        asset = session.scalars(select(MediaAsset).where(MediaAsset.id == media_id)).first()
        if asset is None:
            raise HTTPException(status_code=404, detail="Media asset not found.")
        try:
            blob_bytes = resolved_media_store.get_blob(session.workspace_id, asset.blob_key)
        except BlobNotFoundError:
            raise HTTPException(status_code=404, detail="Media blob not found.") from None
        return Response(
            content=blob_bytes,
            media_type=asset.content_type or "application/octet-stream",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'",
                "Cache-Control": "no-store",
            },
        )

    @app.get("/api/media/{media_id}/meta")
    def api_get_media_metadata(
        media_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        asset = session.scalars(select(MediaAsset).where(MediaAsset.id == media_id)).first()
        if asset is None:
            raise HTTPException(status_code=404, detail="Media asset not found.")
        return {"media_asset": _serialize_media_asset(asset)}

    @app.patch("/api/media/{media_id}")
    def api_update_media_metadata(
        media_id: str,
        payload: MediaAssetUpdate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        asset = session.scalars(select(MediaAsset).where(MediaAsset.id == media_id)).first()
        if asset is None:
            raise HTTPException(status_code=404, detail="Media asset not found.")
        updates = payload.model_dump(exclude_unset=True)
        for field_name, val in updates.items():
            setattr(asset, field_name, val.strip() if isinstance(val, str) else val)
        asset.updated_at = utc_now()
        _handle_db_commit(session)
        return {"media_asset": _serialize_media_asset(asset)}

    @app.delete("/api/media/{media_id}")
    def api_delete_media_asset(
        media_id: str,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to delete media assets.")
        asset = session.scalars(select(MediaAsset).where(MediaAsset.id == media_id)).first()
        if asset is None:
            raise HTTPException(status_code=404, detail="Media asset not found.")
        # Rely strictly on commit-safe attach_blob_cleanup_hooks; never delete blob before commit.
        session.delete(asset)
        _handle_db_commit(session)
        return {"deleted": True, "id": media_id}

    # -----------------------------------------------------------------------
    # People and PersonChannels
    # -----------------------------------------------------------------------

    @app.get("/api/people/duplicates")
    def api_list_duplicate_people(
        include_ignored: bool = Query(default=False),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        suggestions = dedupe_mod.find_duplicate_suggestions(
            session, include_ignored=include_ignored
        )
        return {
            "suggestions": suggestions,
            "total": len(suggestions),
        }

    @app.post("/api/people/duplicates/ignore")
    def api_ignore_duplicate_pair(
        payload: DuplicateIgnoreInput,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        try:
            pa_id, pb_id = dedupe_mod.canonical_pair(payload.person_a_id, payload.person_b_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        pa = session.scalars(select(Person).where(Person.id == pa_id)).first()
        pb = session.scalars(select(Person).where(Person.id == pb_id)).first()
        if pa is None or pb is None:
            raise HTTPException(status_code=404, detail="One or both contacts not found.")
        existing = session.scalars(
            select(DuplicatePairIgnore).where(
                DuplicatePairIgnore.person_a_id == pa_id,
                DuplicatePairIgnore.person_b_id == pb_id,
            )
        ).first()
        if existing is None:
            existing = DuplicatePairIgnore(
                workspace_id=session.workspace_id,
                person_a_id=pa_id,
                person_b_id=pb_id,
                reason=payload.reason.strip(),
                created_at=utc_now(),
            )
            session.add(existing)
        elif payload.reason.strip():
            existing.reason = payload.reason.strip()
        _handle_db_commit(session)
        return {
            "ignored": True,
            "person_a_id": pa_id,
            "person_b_id": pb_id,
            "reason": existing.reason,
        }

    @app.post("/api/people/duplicates/unignore")
    def api_unignore_duplicate_pair(
        payload: DuplicateIgnoreInput,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        try:
            pa_id, pb_id = dedupe_mod.canonical_pair(payload.person_a_id, payload.person_b_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        session.execute(
            delete(DuplicatePairIgnore).where(
                DuplicatePairIgnore.person_a_id == pa_id,
                DuplicatePairIgnore.person_b_id == pb_id,
            )
        )
        _handle_db_commit(session)
        return {"ignored": False, "person_a_id": pa_id, "person_b_id": pb_id}

    @app.post("/api/people/merge")
    def api_merge_people(
        payload: MergePeopleInput,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to merge contacts.")
        # Validate URL fields if overridden
        for url_field in ("private_notes_url", "address_source_url", "evidence_url"):
            if url_field in payload.fields:
                raw_url = str(payload.fields[url_field] or "").strip()
                if raw_url:
                    _validate_url_or_422(raw_url, field_label=url_field)
        try:
            keep, stats = dedupe_mod.merge_people(
                session,
                keep_person_id=payload.keep_person_id.strip(),
                merge_person_id=payload.merge_person_id.strip(),
                field_overrides=payload.fields,
            )
        except LookupError as exc:
            session.rollback()
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            session.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from None
        _handle_db_commit(session)
        channels = list(
            session.scalars(
                select(PersonChannel)
                .where(PersonChannel.person_id == keep.id)
                .order_by(PersonChannel.is_primary.desc(), PersonChannel.created_at.asc())
            ).all()
        )
        occasions = list(
            session.scalars(
                select(OccasionDate)
                .where(OccasionDate.person_id == keep.id)
                .order_by(OccasionDate.month.asc(), OccasionDate.day.asc())
            ).all()
        )
        return {
            "merged": True,
            "merged_from_id": payload.merge_person_id.strip(),
            "person": _serialize_person(keep, channels=channels, occasions=occasions),
            "stats": stats,
        }

    @app.get("/api/people")
    def api_list_people(
        q: str = "",
        circle: str = "",
        household_id: str = "",
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        stmt = select(Person).order_by(Person.sort_order.asc(), Person.name.asc(), Person.id.asc())
        if circle.strip():
            stmt = stmt.where(Person.circle == circle.strip())
        if household_id.strip():
            stmt = stmt.where(Person.household_id == household_id.strip())
        if q.strip():
            pat = f"%{q.strip()}%"
            stmt = stmt.where(
                or_(
                    Person.name.ilike(pat),
                    Person.salutation_name.ilike(pat),
                    Person.affiliation.ilike(pat),
                    Person.position.ilike(pat),
                    Person.circle.ilike(pat),
                    Person.geography.ilike(pat),
                )
            )
        people = list(session.scalars(stmt).all())
        person_ids = [p.id for p in people]

        channels_map: dict[str, list[PersonChannel]] = {pid: [] for pid in person_ids}
        occasions_map: dict[str, list[OccasionDate]] = {pid: [] for pid in person_ids}
        if person_ids:
            for ch in session.scalars(
                select(PersonChannel)
                .where(PersonChannel.person_id.in_(person_ids))
                .order_by(PersonChannel.is_primary.desc(), PersonChannel.created_at.asc(), PersonChannel.id.asc())
            ).all():
                channels_map.setdefault(ch.person_id, []).append(ch)
            for occ in session.scalars(
                select(OccasionDate)
                .where(OccasionDate.person_id.in_(person_ids))
                .order_by(OccasionDate.month.asc(), OccasionDate.day.asc(), OccasionDate.id.asc())
            ).all():
                occasions_map.setdefault(occ.person_id, []).append(occ)

        return {
            "people": [
                _serialize_person(
                    p,
                    channels=channels_map.get(p.id, []),
                    occasions=occasions_map.get(p.id, []),
                )
                for p in people
            ]
        }

    @app.post("/api/people", status_code=201)
    def api_create_person(
        payload: PersonCreate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        if payload.household_id:
            hh = session.scalars(
                select(Household).where(Household.id == payload.household_id)
            ).first()
            if hh is None:
                raise HTTPException(status_code=404, detail="Household not found in workspace.")

        now = utc_now()
        person = Person(
            workspace_id=session.workspace_id,
            household_id=payload.household_id,
            name=payload.name.strip(),
            salutation_name=payload.salutation_name.strip(),
            circle=payload.circle.strip(),
            history=payload.history,
            private_notes=payload.private_notes,
            private_notes_url=payload.private_notes_url,
            followup_plan=payload.followup_plan,
            geography=payload.geography.strip(),
            affiliation=payload.affiliation.strip(),
            position=payload.position.strip(),
            address_source=payload.address_source.strip(),
            address_source_url=payload.address_source_url.strip(),
            evidence=payload.evidence,
            evidence_url=payload.evidence_url.strip(),
            connected_date=payload.connected_date.strip(),
            latest_sample=payload.latest_sample.strip(),
            keep_in_touch_days=payload.keep_in_touch_days,
            last_contacted_at=_as_utc(payload.last_contacted_at),
            extra_links_json=json.dumps(payload.extra_links, sort_keys=True, ensure_ascii=False),
            extra_comments_json=json.dumps(payload.extra_comments, sort_keys=True, ensure_ascii=False),
            sort_order=payload.sort_order,
            is_placeholder=payload.is_placeholder,
            created_at=now,
            updated_at=now,
        )
        session.add(person)
        session.flush()

        created_channels: list[PersonChannel] = []
        primary_seen_types: set[str] = set()
        for ch_in in payload.channels:
            ctype = ch_in.channel_type.strip()
            is_primary = bool(ch_in.is_primary)
            if is_primary:
                if ctype in primary_seen_types:
                    for prev in created_channels:
                        if prev.channel_type == ctype:
                            prev.is_primary = False
                primary_seen_types.add(ctype)
            ch = PersonChannel(
                workspace_id=session.workspace_id,
                person_id=person.id,
                channel_type=ctype,
                label=ch_in.label.strip(),
                value=ch_in.value.strip(),
                is_primary=is_primary,
                verified=ch_in.verified,
                source=ch_in.source.strip(),
                created_at=now,
                updated_at=now,
            )
            session.add(ch)
            created_channels.append(ch)

        created_occasions: list[OccasionDate] = []
        for occ_in in payload.occasions:
            if occ_in.occasion_type not in VALID_OCCASION_TYPES:
                raise HTTPException(status_code=422, detail=f"Invalid occasion_type: {occ_in.occasion_type!r}")
            if occ_in.recurrence not in VALID_RECURRENCES:
                raise HTTPException(status_code=422, detail=f"Invalid recurrence: {occ_in.recurrence!r}")
            year, month, day = occ_in.year, occ_in.month, occ_in.day
            if month is None and day is None and occ_in.raw_date:
                year, month, day = xlsx_io._parse_date_parts(occ_in.raw_date)
            occ = OccasionDate(
                workspace_id=session.workspace_id,
                person_id=person.id,
                occasion_type=occ_in.occasion_type,
                label=occ_in.label.strip(),
                raw_date=occ_in.raw_date.strip(),
                month=month,
                day=day,
                year=year,
                recurrence=occ_in.recurrence,
                notes=occ_in.notes,
                created_at=now,
                updated_at=now,
            )
            session.add(occ)
            created_occasions.append(occ)

        _handle_db_commit(session)
        return {
            "person": _serialize_person(
                person,
                channels=created_channels,
                occasions=created_occasions,
            )
        }

    @app.get("/api/people/{person_id}")
    def api_get_person(
        person_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        person = session.scalars(select(Person).where(Person.id == person_id)).first()
        if person is None:
            raise HTTPException(status_code=404, detail="Person not found.")
        channels = list(
            session.scalars(
                select(PersonChannel)
                .where(PersonChannel.person_id == person.id)
                .order_by(PersonChannel.is_primary.desc(), PersonChannel.created_at.asc())
            ).all()
        )
        occasions = list(
            session.scalars(
                select(OccasionDate)
                .where(OccasionDate.person_id == person.id)
                .order_by(OccasionDate.month.asc(), OccasionDate.day.asc())
            ).all()
        )
        return {
            "person": _serialize_person(person, channels=channels, occasions=occasions),
        }

    def _update_person_impl(
        person_id: str,
        payload: PersonUpdate,
        session: WorkspaceScopedSession,
    ) -> dict[str, Any]:
        person = session.scalars(select(Person).where(Person.id == person_id)).first()
        if person is None:
            raise HTTPException(status_code=404, detail="Person not found.")
        updates = payload.model_dump(exclude_unset=True)
        if "household_id" in updates and updates["household_id"] is not None:
            hh = session.scalars(
                select(Household).where(Household.id == updates["household_id"])
            ).first()
            if hh is None:
                raise HTTPException(status_code=404, detail="Household not found in workspace.")
        for field_name, val in updates.items():
            if field_name == "extra_links":
                person.extra_links_json = json.dumps(val or {}, sort_keys=True, ensure_ascii=False)
            elif field_name == "extra_comments":
                person.extra_comments_json = json.dumps(val or {}, sort_keys=True, ensure_ascii=False)
            elif field_name == "last_contacted_at":
                person.last_contacted_at = _as_utc(val)
            else:
                setattr(person, field_name, val)
        person.updated_at = utc_now()
        _handle_db_commit(session)
        channels = list(
            session.scalars(
                select(PersonChannel).where(PersonChannel.person_id == person.id)
            ).all()
        )
        occasions = list(
            session.scalars(
                select(OccasionDate).where(OccasionDate.person_id == person.id)
            ).all()
        )
        return {"person": _serialize_person(person, channels=channels, occasions=occasions)}

    @app.patch("/api/people/{person_id}")
    def api_patch_person(
        person_id: str,
        payload: PersonUpdate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        return _update_person_impl(person_id, payload, session)

    @app.put("/api/people/{person_id}")
    def api_put_person(
        person_id: str,
        payload: PersonUpdate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        return _update_person_impl(person_id, payload, session)

    @app.delete("/api/people/{person_id}")
    def api_delete_person(
        person_id: str,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to delete contacts.")
        person = session.scalars(select(Person).where(Person.id == person_id)).first()
        if person is None:
            raise HTTPException(status_code=404, detail="Person not found.")
        session.execute(
            delete(DuplicatePairIgnore).where(
                or_(
                    DuplicatePairIgnore.person_a_id == person.id,
                    DuplicatePairIgnore.person_b_id == person.id,
                )
            )
        )
        session.execute(delete(PersonChannel).where(PersonChannel.person_id == person.id))
        session.execute(delete(OccasionDate).where(OccasionDate.person_id == person.id))
        session.delete(person)
        _handle_db_commit(session)
        return {"deleted": True, "id": person_id}

    # Person channels
    @app.get("/api/people/{person_id}/channels")
    def api_list_person_channels(
        person_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        person = session.scalars(select(Person).where(Person.id == person_id)).first()
        if person is None:
            raise HTTPException(status_code=404, detail="Person not found.")
        channels = list(
            session.scalars(
                select(PersonChannel)
                .where(PersonChannel.person_id == person.id)
                .order_by(PersonChannel.is_primary.desc(), PersonChannel.created_at.asc())
            ).all()
        )
        return {"channels": [_serialize_channel(c) for c in channels]}

    @app.post("/api/people/{person_id}/channels", status_code=201)
    def api_create_person_channel(
        person_id: str,
        payload: ChannelInput,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        person = session.scalars(select(Person).where(Person.id == person_id)).first()
        if person is None:
            raise HTTPException(status_code=404, detail="Person not found.")
        ctype = payload.channel_type.strip()
        now = utc_now()
        if payload.is_primary:
            for existing in session.scalars(
                select(PersonChannel).where(
                    PersonChannel.person_id == person.id,
                    PersonChannel.channel_type == ctype,
                    PersonChannel.is_primary.is_(True),
                )
            ).all():
                existing.is_primary = False
                existing.updated_at = now
        ch = PersonChannel(
            workspace_id=session.workspace_id,
            person_id=person.id,
            channel_type=ctype,
            label=payload.label.strip(),
            value=payload.value.strip(),
            is_primary=payload.is_primary,
            verified=payload.verified,
            source=payload.source.strip(),
            created_at=now,
            updated_at=now,
        )
        session.add(ch)
        _handle_db_commit(session)
        return {"channel": _serialize_channel(ch)}

    @app.patch("/api/person-channels/{channel_id}")
    @app.patch("/api/people/{person_id}/channels/{channel_id}")
    def api_update_person_channel(
        channel_id: str,
        payload: ChannelUpdate,
        person_id: str | None = None,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        stmt = select(PersonChannel).where(PersonChannel.id == channel_id)
        if person_id is not None:
            stmt = stmt.where(PersonChannel.person_id == person_id)
        ch = session.scalars(stmt).first()
        if ch is None:
            raise HTTPException(status_code=404, detail="Person channel not found.")
        updates = payload.model_dump(exclude_unset=True)
        now = utc_now()
        target_type = str(updates.get("channel_type") or ch.channel_type).strip()
        if updates.get("is_primary") is True:
            for other in session.scalars(
                select(PersonChannel).where(
                    PersonChannel.person_id == ch.person_id,
                    PersonChannel.channel_type == target_type,
                    PersonChannel.id != ch.id,
                    PersonChannel.is_primary.is_(True),
                )
            ).all():
                other.is_primary = False
                other.updated_at = now
        for field_name, val in updates.items():
            setattr(ch, field_name, val.strip() if isinstance(val, str) else val)
        ch.updated_at = now
        _handle_db_commit(session)
        return {"channel": _serialize_channel(ch)}

    @app.delete("/api/person-channels/{channel_id}")
    @app.delete("/api/people/{person_id}/channels/{channel_id}")
    def api_delete_person_channel(
        channel_id: str,
        person_id: str | None = None,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        stmt = select(PersonChannel).where(PersonChannel.id == channel_id)
        if person_id is not None:
            stmt = stmt.where(PersonChannel.person_id == person_id)
        ch = session.scalars(stmt).first()
        if ch is None:
            raise HTTPException(status_code=404, detail="Person channel not found.")
        session.delete(ch)
        _handle_db_commit(session)
        return {"deleted": True, "id": channel_id}

    # -----------------------------------------------------------------------
    # Directory entries (search and promote into people)
    # -----------------------------------------------------------------------

    @app.get("/api/directory")
    def api_list_directory(
        q: str = "",
        unpromoted_only: bool = False,
        limit: int = Query(default=200, ge=1, le=2000),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        stmt = select(DirectoryEntry).order_by(DirectoryEntry.name.asc(), DirectoryEntry.id.asc())
        if unpromoted_only:
            stmt = stmt.where(DirectoryEntry.promoted_person_id.is_(None))
        if q.strip():
            pat = f"%{q.strip()}%"
            stmt = stmt.where(
                or_(
                    DirectoryEntry.name.ilike(pat),
                    DirectoryEntry.organization.ilike(pat),
                    DirectoryEntry.role_at_export.ilike(pat),
                    DirectoryEntry.export_email.ilike(pat),
                )
            )
        entries = list(session.scalars(stmt.limit(limit)).all())
        return {"entries": [_serialize_directory_entry(e) for e in entries]}

    @app.post("/api/directory", status_code=201)
    def api_create_directory_entry(
        payload: DirectoryEntryCreate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        now = utc_now()
        entry = DirectoryEntry(
            workspace_id=session.workspace_id,
            name=payload.name.strip(),
            status_at_import=payload.status_at_import.strip(),
            organization=payload.organization.strip(),
            role_at_export=payload.role_at_export.strip(),
            connected_date=payload.connected_date.strip(),
            messages_out_in=payload.messages_out_in.strip(),
            endorsements=payload.endorsements.strip(),
            linkedin_url=payload.linkedin_url.strip(),
            export_email=payload.export_email.strip(),
            created_at=now,
            updated_at=now,
        )
        session.add(entry)
        _handle_db_commit(session)
        return {"entry": _serialize_directory_entry(entry)}

    @app.get("/api/directory/{entry_id}")
    def api_get_directory_entry(
        entry_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        entry = session.scalars(select(DirectoryEntry).where(DirectoryEntry.id == entry_id)).first()
        if entry is None:
            raise HTTPException(status_code=404, detail="Directory entry not found.")
        return {"entry": _serialize_directory_entry(entry)}

    @app.get("/api/directory/{entry_id}/duplicates")
    def api_directory_entry_duplicates(
        entry_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        entry = session.scalars(select(DirectoryEntry).where(DirectoryEntry.id == entry_id)).first()
        if entry is None:
            raise HTTPException(status_code=404, detail="Directory entry not found.")
        matches = dedupe_mod.find_duplicates_for_directory_entry(session, entry)
        return {"entry_id": entry_id, "matches": matches}

    @app.post("/api/directory/{entry_id}/promote")
    def api_promote_directory_entry(
        entry_id: str,
        payload: DirectoryPromoteInput | None = None,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        entry = session.scalars(select(DirectoryEntry).where(DirectoryEntry.id == entry_id)).first()
        if entry is None:
            raise HTTPException(status_code=404, detail="Directory entry not found.")
        opts = payload or DirectoryPromoteInput()

        if opts.private_notes_url.strip():
            _validate_url_or_422(opts.private_notes_url.strip(), field_label="private_notes_url")

        def _append_distinct(existing_val: str, added_val: str) -> str:
            base = (existing_val or "").strip()
            extra = (added_val or "").strip()
            if not extra:
                return existing_val or ""
            if not base:
                return extra
            if extra.lower() in base.lower():
                return existing_val
            return f"{base}\n\n{extra}"

        if opts.link_to_person_id:
            target = session.scalars(
                select(Person).where(Person.id == opts.link_to_person_id.strip())
            ).first()
            if target is None:
                raise HTTPException(status_code=404, detail="Target contact not found in workspace.")
            now = utc_now()
            if opts.circle.strip() and not target.circle.strip():
                target.circle = opts.circle.strip()
            if opts.salutation_name.strip() and not target.salutation_name.strip():
                target.salutation_name = opts.salutation_name.strip()
            if opts.affiliation is not None and opts.affiliation.strip() and not target.affiliation.strip():
                target.affiliation = opts.affiliation.strip()
            if opts.position is not None and opts.position.strip() and not target.position.strip():
                target.position = opts.position.strip()
            if opts.geography.strip() and not target.geography.strip():
                target.geography = opts.geography.strip()
            if opts.address_source.strip() and not target.address_source.strip():
                target.address_source = opts.address_source.strip()
            if opts.keep_in_touch_days is not None and target.keep_in_touch_days is None:
                if opts.keep_in_touch_days < 1:
                    raise HTTPException(status_code=422, detail="keep_in_touch_days must be >= 1.")
                target.keep_in_touch_days = opts.keep_in_touch_days
            if opts.history.strip():
                target.history = _append_distinct(target.history, opts.history)
            if opts.private_notes.strip():
                target.private_notes = _append_distinct(target.private_notes, opts.private_notes)
            if opts.private_notes_url.strip() and not target.private_notes_url.strip():
                target.private_notes_url = opts.private_notes_url.strip()
            if opts.followup_plan.strip():
                target.followup_plan = _append_distinct(target.followup_plan, opts.followup_plan)
            target.updated_at = now

            existing_channels = list(
                session.scalars(
                    select(PersonChannel).where(PersonChannel.person_id == target.id)
                ).all()
            )
            email_val = (
                opts.export_email.strip() if opts.export_email is not None else entry.export_email.strip()
            )
            li_val = (
                opts.linkedin_url.strip() if opts.linkedin_url is not None else entry.linkedin_url.strip()
            )
            existing_norm_emails = {
                dedupe_mod.normalize_email(c.value)
                for c in existing_channels
                if c.channel_type in ("email", "work_email")
            }
            if email_val and dedupe_mod.normalize_email(email_val) not in existing_norm_emails:
                has_primary = any(c.channel_type == "email" and c.is_primary for c in existing_channels)
                ch_email = PersonChannel(
                    workspace_id=session.workspace_id,
                    person_id=target.id,
                    channel_type="email",
                    label="directory",
                    value=email_val,
                    is_primary=not has_primary,
                    verified=False,
                    source="directory",
                    created_at=now,
                    updated_at=now,
                )
                session.add(ch_email)
                existing_channels.append(ch_email)

            existing_li_keys = {
                dedupe_mod._extract_social_key(c.value, c.channel_type, c.label)
                for c in existing_channels
            }
            if li_val:
                li_key = dedupe_mod._extract_social_key(li_val, "linkedin", "linkedin")
                if li_key is None or li_key not in existing_li_keys:
                    ch_li = PersonChannel(
                        workspace_id=session.workspace_id,
                        person_id=target.id,
                        channel_type="linkedin",
                        label="linkedin",
                        value=li_val,
                        is_primary=False,
                        verified=False,
                        source="directory",
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(ch_li)
                    existing_channels.append(ch_li)

            entry.promoted_person_id = target.id
            entry.updated_at = now
            if opts.campaign_id:
                camp = session.scalars(select(Campaign).where(Campaign.id == opts.campaign_id)).first()
                if camp is None:
                    raise HTTPException(status_code=404, detail="Campaign not found in workspace.")
                already_in_camp = session.scalars(
                    select(CampaignItem).where(
                        CampaignItem.campaign_id == camp.id,
                        CampaignItem.person_id == target.id,
                    )
                ).first()
                if already_in_camp is None:
                    session.add(
                        CampaignItem(
                            workspace_id=session.workspace_id,
                            campaign_id=camp.id,
                            person_id=target.id,
                            household_id=None,
                            wave=opts.wave.strip(),
                            decision="Review",
                            created_at=now,
                            updated_at=now,
                        )
                    )
            _handle_db_commit(session)
            occasions = list(
                session.scalars(select(OccasionDate).where(OccasionDate.person_id == target.id)).all()
            )
            return {
                "already_promoted": True,
                "linked_existing": True,
                "entry": _serialize_directory_entry(entry),
                "person": _serialize_person(target, channels=existing_channels, occasions=occasions),
            }

        if entry.promoted_person_id:
            existing = session.scalars(
                select(Person).where(Person.id == entry.promoted_person_id)
            ).first()
            if existing is not None:
                channels = list(
                    session.scalars(
                        select(PersonChannel).where(PersonChannel.person_id == existing.id)
                    ).all()
                )
                return {
                    "already_promoted": True,
                    "entry": _serialize_directory_entry(entry),
                    "person": _serialize_person(existing, channels=channels),
                }

        if opts.keep_in_touch_days is not None and opts.keep_in_touch_days < 1:
            raise HTTPException(status_code=422, detail="keep_in_touch_days must be >= 1.")

        now = utc_now()
        name_parts = entry.name.split()
        salutation = opts.salutation_name.strip() or (name_parts[0] if name_parts else "")
        affiliation = (
            opts.affiliation.strip() if opts.affiliation is not None else entry.organization
        )
        position = (
            opts.position.strip() if opts.position is not None else entry.role_at_export
        )
        person = Person(
            workspace_id=session.workspace_id,
            name=entry.name,
            salutation_name=salutation,
            circle=opts.circle.strip(),
            affiliation=affiliation,
            position=position,
            geography=opts.geography.strip(),
            history=opts.history.strip(),
            private_notes=opts.private_notes.strip(),
            private_notes_url=opts.private_notes_url.strip(),
            followup_plan=opts.followup_plan.strip(),
            address_source=opts.address_source.strip() or "directory",
            keep_in_touch_days=opts.keep_in_touch_days,
            connected_date=entry.connected_date,
            extra_links_json=entry.extra_links_json,
            extra_comments_json=entry.extra_comments_json,
            created_at=now,
            updated_at=now,
        )
        session.add(person)
        session.flush()

        email_val = (
            opts.export_email.strip() if opts.export_email is not None else entry.export_email.strip()
        )
        linkedin_val = (
            opts.linkedin_url.strip() if opts.linkedin_url is not None else entry.linkedin_url.strip()
        )
        channels: list[PersonChannel] = []
        if email_val:
            ch_email = PersonChannel(
                workspace_id=session.workspace_id,
                person_id=person.id,
                channel_type="email",
                label="primary",
                value=email_val,
                is_primary=True,
                verified=False,
                source="directory",
                created_at=now,
                updated_at=now,
            )
            session.add(ch_email)
            channels.append(ch_email)
        if linkedin_val:
            ch_li = PersonChannel(
                workspace_id=session.workspace_id,
                person_id=person.id,
                channel_type="linkedin",
                label="linkedin",
                value=linkedin_val,
                is_primary=False,
                verified=False,
                source="directory",
                created_at=now,
                updated_at=now,
            )
            session.add(ch_li)
            channels.append(ch_li)

        entry.promoted_person_id = person.id
        entry.updated_at = now

        if opts.campaign_id:
            camp = session.scalars(
                select(Campaign).where(Campaign.id == opts.campaign_id)
            ).first()
            if camp is None:
                raise HTTPException(status_code=404, detail="Campaign not found in workspace.")
            session.add(
                CampaignItem(
                    workspace_id=session.workspace_id,
                    campaign_id=camp.id,
                    person_id=person.id,
                    household_id=None,
                    wave=opts.wave.strip(),
                    decision="Review",
                    created_at=now,
                    updated_at=now,
                )
            )

        _handle_db_commit(session)
        return {
            "already_promoted": False,
            "entry": _serialize_directory_entry(entry),
            "person": _serialize_person(person, channels=channels),
        }

    # -----------------------------------------------------------------------
    # Households
    # -----------------------------------------------------------------------

    @app.get("/api/households")
    def api_list_households(
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        households = list(
            session.scalars(select(Household).order_by(Household.name.asc(), Household.id.asc())).all()
        )
        hh_ids = [h.id for h in households]
        members_map: dict[str, list[Person]] = {hid: [] for hid in hh_ids}
        if hh_ids:
            for member in session.scalars(
                select(Person)
                .where(Person.household_id.in_(hh_ids))
                .order_by(Person.sort_order.asc(), Person.name.asc())
            ).all():
                if member.household_id:
                    members_map.setdefault(member.household_id, []).append(member)
        return {
            "households": [_serialize_household(h, members_map.get(h.id, [])) for h in households]
        }

    @app.post("/api/households", status_code=201)
    def api_create_household(
        payload: HouseholdCreate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        now = utc_now()
        hh = Household(
            workspace_id=session.workspace_id,
            name=payload.name.strip(),
            salutation_name=payload.salutation_name.strip(),
            postal_address=payload.postal_address,
            notes=payload.notes,
            created_at=now,
            updated_at=now,
        )
        session.add(hh)
        session.flush()

        members: list[Person] = []
        if payload.member_ids:
            found = list(
                session.scalars(select(Person).where(Person.id.in_(payload.member_ids))).all()
            )
            if len(found) != len(set(payload.member_ids)):
                raise HTTPException(status_code=404, detail="One or more member_ids were not found in workspace.")
            for m in found:
                m.household_id = hh.id
                m.updated_at = now
                members.append(m)

        _handle_db_commit(session)
        return {"household": _serialize_household(hh, members)}

    @app.get("/api/households/{household_id}")
    def api_get_household(
        household_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        hh = session.scalars(select(Household).where(Household.id == household_id)).first()
        if hh is None:
            raise HTTPException(status_code=404, detail="Household not found.")
        members = list(
            session.scalars(
                select(Person)
                .where(Person.household_id == hh.id)
                .order_by(Person.sort_order.asc(), Person.name.asc())
            ).all()
        )
        return {"household": _serialize_household(hh, members)}

    @app.patch("/api/households/{household_id}")
    @app.put("/api/households/{household_id}")
    def api_update_household(
        household_id: str,
        payload: HouseholdUpdate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        hh = session.scalars(select(Household).where(Household.id == household_id)).first()
        if hh is None:
            raise HTTPException(status_code=404, detail="Household not found.")
        updates = payload.model_dump(exclude_unset=True)
        now = utc_now()
        member_ids = updates.pop("member_ids", None)
        for field_name, val in updates.items():
            setattr(hh, field_name, val.strip() if isinstance(val, str) and field_name in ("name", "salutation_name") else val)
        hh.updated_at = now

        if member_ids is not None:
            target_set = set(member_ids)
            current_members = list(
                session.scalars(select(Person).where(Person.household_id == hh.id)).all()
            )
            for cm in current_members:
                if cm.id not in target_set:
                    cm.household_id = None
                    cm.updated_at = now
            if target_set:
                new_members = list(
                    session.scalars(select(Person).where(Person.id.in_(target_set))).all()
                )
                if len(new_members) != len(target_set):
                    raise HTTPException(status_code=404, detail="One or more member_ids were not found in workspace.")
                for nm in new_members:
                    nm.household_id = hh.id
                    nm.updated_at = now

        _handle_db_commit(session)
        members = list(
            session.scalars(
                select(Person)
                .where(Person.household_id == hh.id)
                .order_by(Person.sort_order.asc(), Person.name.asc())
            ).all()
        )
        return {"household": _serialize_household(hh, members)}

    @app.delete("/api/households/{household_id}")
    def api_delete_household(
        household_id: str,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to delete households.")
        hh = session.scalars(select(Household).where(Household.id == household_id)).first()
        if hh is None:
            raise HTTPException(status_code=404, detail="Household not found.")
        session.delete(hh)
        _handle_db_commit(session)
        return {"deleted": True, "id": household_id}

    # -----------------------------------------------------------------------
    # Occasion dates and Today/Upcoming
    # -----------------------------------------------------------------------

    @app.get("/api/occasion-dates")
    @app.get("/api/people/{person_id}/occasion-dates")
    def api_list_occasion_dates(
        person_id: str | None = None,
        occasion_type: str = "",
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        stmt = select(OccasionDate).order_by(
            OccasionDate.month.asc(), OccasionDate.day.asc(), OccasionDate.id.asc()
        )
        if person_id is not None:
            stmt = stmt.where(OccasionDate.person_id == person_id)
        if occasion_type.strip():
            stmt = stmt.where(OccasionDate.occasion_type == occasion_type.strip())
        rows = list(session.scalars(stmt).all())
        return {"occasion_dates": [_serialize_occasion(o) for o in rows]}

    @app.post("/api/occasion-dates", status_code=201)
    @app.post("/api/people/{person_id}/occasion-dates", status_code=201)
    def api_create_occasion_date(
        payload: OccasionInput,
        person_id: str | None = None,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        resolved_pid = person_id or payload.person_id
        if not resolved_pid:
            raise HTTPException(status_code=422, detail="person_id is required.")
        person = session.scalars(select(Person).where(Person.id == resolved_pid)).first()
        if person is None:
            raise HTTPException(status_code=404, detail="Person not found.")
        if payload.occasion_type not in VALID_OCCASION_TYPES:
            raise HTTPException(status_code=422, detail=f"Invalid occasion_type: {payload.occasion_type!r}")
        if payload.recurrence not in VALID_RECURRENCES:
            raise HTTPException(status_code=422, detail=f"Invalid recurrence: {payload.recurrence!r}")
        year, month, day = payload.year, payload.month, payload.day
        if month is None and day is None and payload.raw_date:
            year, month, day = xlsx_io._parse_date_parts(payload.raw_date)
        now = utc_now()
        occ = OccasionDate(
            workspace_id=session.workspace_id,
            person_id=person.id,
            occasion_type=payload.occasion_type,
            label=payload.label.strip(),
            raw_date=payload.raw_date.strip(),
            month=month,
            day=day,
            year=year,
            recurrence=payload.recurrence,
            notes=payload.notes,
            created_at=now,
            updated_at=now,
        )
        session.add(occ)
        _handle_db_commit(session)
        return {"occasion_date": _serialize_occasion(occ)}

    @app.patch("/api/occasion-dates/{occasion_id}")
    def api_update_occasion_date(
        occasion_id: str,
        payload: OccasionUpdate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        occ = session.scalars(select(OccasionDate).where(OccasionDate.id == occasion_id)).first()
        if occ is None:
            raise HTTPException(status_code=404, detail="Occasion date not found.")
        updates = payload.model_dump(exclude_unset=True)
        if "occasion_type" in updates and updates["occasion_type"] not in VALID_OCCASION_TYPES:
            raise HTTPException(status_code=422, detail="Invalid occasion_type.")
        if "recurrence" in updates and updates["recurrence"] not in VALID_RECURRENCES:
            raise HTTPException(status_code=422, detail="Invalid recurrence.")
        if (
            "raw_date" in updates
            and "month" not in updates
            and "day" not in updates
            and updates["raw_date"]
        ):
            parsed_y, parsed_m, parsed_d = xlsx_io._parse_date_parts(str(updates["raw_date"]))
            if "year" not in updates:
                updates["year"] = parsed_y
            updates["month"] = parsed_m
            updates["day"] = parsed_d
        for field_name, val in updates.items():
            setattr(occ, field_name, val)
        occ.updated_at = utc_now()
        _handle_db_commit(session)
        return {"occasion_date": _serialize_occasion(occ)}

    @app.delete("/api/occasion-dates/{occasion_id}")
    def api_delete_occasion_date(
        occasion_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        occ = session.scalars(select(OccasionDate).where(OccasionDate.id == occasion_id)).first()
        if occ is None:
            raise HTTPException(status_code=404, detail="Occasion date not found.")
        session.delete(occ)
        _handle_db_commit(session)
        return {"deleted": True, "id": occasion_id}

    @app.get("/api/today-upcoming")
    def api_today_upcoming(
        days: int = Query(default=30, ge=0, le=366),
        as_of: str | None = None,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        if as_of:
            try:
                as_of_date = date.fromisoformat(as_of.strip())
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=f"Invalid as_of date: {as_of!r}") from exc
        else:
            as_of_date = utc_now().date()

        people = list(session.scalars(select(Person)).all())
        people_by_id = {p.id: p for p in people}
        occasions = list(session.scalars(select(OccasionDate)).all())

        upcoming_occasions: list[dict[str, Any]] = []
        for occ in occasions:
            next_dt = _next_occurrence_date(occ, as_of_date)
            if next_dt is None:
                continue
            delta = (next_dt - as_of_date).days
            if 0 <= delta <= days:
                person = people_by_id.get(occ.person_id)
                upcoming_occasions.append(
                    {
                        "id": occ.id,
                        "person_id": occ.person_id,
                        "person_name": person.name if person is not None else "",
                        "occasion_type": occ.occasion_type,
                        "label": occ.label or occ.occasion_type.replace("_", " ").title(),
                        "next_date": next_dt.isoformat(),
                        "days_until": delta,
                        "is_today": delta == 0,
                        "recurrence": occ.recurrence,
                        "notes": occ.notes,
                    }
                )
        upcoming_occasions.sort(
            key=lambda item: (item["days_until"], item["person_name"].lower(), item["id"])
        )

        overdue_contacts: list[dict[str, Any]] = []
        for person in people:
            cadence = person.keep_in_touch_days
            if cadence is None or cadence <= 0:
                continue
            if person.last_contacted_at is None:
                overdue_contacts.append(
                    {
                        "person_id": person.id,
                        "person_name": person.name,
                        "circle": person.circle,
                        "keep_in_touch_days": cadence,
                        "last_contacted_at": None,
                        "days_since_contact": None,
                        "days_overdue": cadence,
                    }
                )
                continue
            last_date = _as_utc(person.last_contacted_at).date()  # type: ignore[union-attr]
            elapsed = (as_of_date - last_date).days
            if elapsed >= cadence:
                overdue_contacts.append(
                    {
                        "person_id": person.id,
                        "person_name": person.name,
                        "circle": person.circle,
                        "keep_in_touch_days": cadence,
                        "last_contacted_at": _iso_dt(person.last_contacted_at),
                        "days_since_contact": elapsed,
                        "days_overdue": elapsed - cadence,
                    }
                )

        overdue_contacts.sort(
            key=lambda item: (
                0 if item["last_contacted_at"] is None else 1,
                -(item["days_overdue"] or 0),
                item["person_name"].lower(),
            )
        )

        return {
            "as_of": as_of_date.isoformat(),
            "lookahead_days": days,
            "today": [item for item in upcoming_occasions if item["is_today"]],
            "upcoming_occasions": upcoming_occasions,
            "overdue_contacts": overdue_contacts,
        }

    # -----------------------------------------------------------------------
    # Campaigns and CampaignItems
    # -----------------------------------------------------------------------

    @app.get("/api/campaigns")
    def api_list_campaigns(
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        campaigns = list(
            session.scalars(select(Campaign).order_by(Campaign.created_at.desc(), Campaign.id.asc())).all()
        )
        items = list(session.scalars(select(CampaignItem)).all())
        counts_map: dict[str, dict[str, int]] = {c.id: {} for c in campaigns}
        for item in items:
            bucket = counts_map.setdefault(item.campaign_id, {})
            bucket[item.decision] = bucket.get(item.decision, 0) + 1
        return {
            "campaigns": [_serialize_campaign(c, counts_map.get(c.id, {})) for c in campaigns]
        }

    @app.post("/api/campaigns", status_code=201)
    def api_create_campaign(
        payload: CampaignCreate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        now = utc_now()
        camp = Campaign(
            workspace_id=session.workspace_id,
            name=payload.name.strip(),
            occasion_type=payload.occasion_type.strip(),
            description=payload.description,
            status=payload.status.strip(),
            default_template=payload.default_template.strip(),
            created_at=now,
            updated_at=now,
        )
        session.add(camp)
        _handle_db_commit(session)
        return {"campaign": _serialize_campaign(camp, {})}

    @app.get("/api/campaigns/{campaign_id}")
    def api_get_campaign(
        campaign_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        camp = session.scalars(select(Campaign).where(Campaign.id == campaign_id)).first()
        if camp is None:
            raise HTTPException(status_code=404, detail="Campaign not found.")
        items = list(
            session.scalars(
                select(CampaignItem)
                .where(CampaignItem.campaign_id == camp.id)
                .order_by(CampaignItem.sort_order.asc(), CampaignItem.id.asc())
            ).all()
        )
        counts: dict[str, int] = {}
        for item in items:
            counts[item.decision] = counts.get(item.decision, 0) + 1
        return {
            "campaign": _serialize_campaign(camp, counts),
            "items": [_serialize_campaign_item(i) for i in items],
        }

    @app.patch("/api/campaigns/{campaign_id}")
    def api_update_campaign(
        campaign_id: str,
        payload: CampaignUpdate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        camp = session.scalars(select(Campaign).where(Campaign.id == campaign_id)).first()
        if camp is None:
            raise HTTPException(status_code=404, detail="Campaign not found.")
        for field_name, val in payload.model_dump(exclude_unset=True).items():
            setattr(camp, field_name, val.strip() if isinstance(val, str) and field_name != "description" else val)
        camp.updated_at = utc_now()
        _handle_db_commit(session)
        return {"campaign": _serialize_campaign(camp)}

    @app.delete("/api/campaigns/{campaign_id}")
    def api_delete_campaign(
        campaign_id: str,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to delete campaigns.")
        camp = session.scalars(select(Campaign).where(Campaign.id == campaign_id)).first()
        if camp is None:
            raise HTTPException(status_code=404, detail="Campaign not found.")
        session.delete(camp)
        _handle_db_commit(session)
        return {"deleted": True, "id": campaign_id}

    @app.get("/api/campaigns/{campaign_id}/items")
    def api_list_campaign_items(
        campaign_id: str,
        decision: str = "",
        wave: str = "",
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        camp = session.scalars(select(Campaign).where(Campaign.id == campaign_id)).first()
        if camp is None:
            raise HTTPException(status_code=404, detail="Campaign not found.")
        stmt = (
            select(CampaignItem)
            .where(CampaignItem.campaign_id == camp.id)
            .order_by(CampaignItem.sort_order.asc(), CampaignItem.id.asc())
        )
        if decision.strip():
            stmt = stmt.where(CampaignItem.decision == decision.strip())
        if wave.strip():
            stmt = stmt.where(CampaignItem.wave == wave.strip())
        items = list(session.scalars(stmt).all())
        return {"items": [_serialize_campaign_item(i) for i in items]}

    @app.post("/api/campaigns/{campaign_id}/items", status_code=201)
    def api_create_campaign_item(
        campaign_id: str,
        payload: CampaignItemCreate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        camp = session.scalars(select(Campaign).where(Campaign.id == campaign_id)).first()
        if camp is None:
            raise HTTPException(status_code=404, detail="Campaign not found.")
        _validate_xor_target(payload.person_id, payload.household_id)
        if payload.decision not in VALID_DECISIONS:
            raise HTTPException(status_code=422, detail=f"Invalid decision: {payload.decision!r}")
        if payload.person_id:
            if session.scalars(select(Person).where(Person.id == payload.person_id)).first() is None:
                raise HTTPException(status_code=404, detail="Person not found in workspace.")
        if payload.household_id:
            if session.scalars(select(Household).where(Household.id == payload.household_id)).first() is None:
                raise HTTPException(status_code=404, detail="Household not found in workspace.")

        now = utc_now()
        item = CampaignItem(
            workspace_id=session.workspace_id,
            campaign_id=camp.id,
            person_id=payload.person_id,
            household_id=payload.household_id,
            wave=payload.wave.strip(),
            decision=payload.decision,
            note_idea=payload.note_idea,
            note_idea_comment=payload.note_idea_comment,
            approved_detail=payload.approved_detail,
            sent_on=payload.sent_on.strip(),
            sort_order=payload.sort_order,
            created_at=now,
            updated_at=now,
        )
        session.add(item)
        _handle_db_commit(session)
        return {"item": _serialize_campaign_item(item)}

    @app.patch("/api/campaign-items/{item_id}")
    def api_update_campaign_item(
        item_id: str,
        payload: CampaignItemUpdate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        item = session.scalars(select(CampaignItem).where(CampaignItem.id == item_id)).first()
        if item is None:
            raise HTTPException(status_code=404, detail="Campaign item not found.")
        updates = payload.model_dump(exclude_unset=True)
        new_person_id = updates.get("person_id", item.person_id)
        new_household_id = updates.get("household_id", item.household_id)
        _validate_xor_target(new_person_id, new_household_id)
        if "person_id" in updates and updates["person_id"]:
            if session.scalars(select(Person).where(Person.id == updates["person_id"])).first() is None:
                raise HTTPException(status_code=404, detail="Person not found in workspace.")
        if "household_id" in updates and updates["household_id"]:
            if session.scalars(select(Household).where(Household.id == updates["household_id"])).first() is None:
                raise HTTPException(status_code=404, detail="Household not found in workspace.")
        if "decision" in updates and updates["decision"] not in VALID_DECISIONS:
            raise HTTPException(status_code=422, detail=f"Invalid decision: {updates['decision']!r}")
        for field_name, val in updates.items():
            setattr(item, field_name, val)
        item.updated_at = utc_now()
        _handle_db_commit(session)
        return {"item": _serialize_campaign_item(item)}

    @app.delete("/api/campaign-items/{item_id}")
    def api_delete_campaign_item(
        item_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        item = session.scalars(select(CampaignItem).where(CampaignItem.id == item_id)).first()
        if item is None:
            raise HTTPException(status_code=404, detail="Campaign item not found.")
        session.delete(item)
        _handle_db_commit(session)
        return {"deleted": True, "id": item_id}

    # -----------------------------------------------------------------------
    # CardDrafts (ad-hoc with campaign_item_id=NULL and campaign-linked)
    # -----------------------------------------------------------------------

    @app.get("/api/drafts")
    def api_list_drafts(
        campaign_item_id: str | None = None,
        person_id: str | None = None,
        household_id: str | None = None,
        ad_hoc_only: bool = False,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        stmt = select(CardDraft).order_by(CardDraft.updated_at.desc(), CardDraft.id.asc())
        if ad_hoc_only:
            stmt = stmt.where(CardDraft.campaign_item_id.is_(None))
        elif campaign_item_id:
            stmt = stmt.where(CardDraft.campaign_item_id == campaign_item_id)
        if person_id:
            stmt = stmt.where(CardDraft.person_id == person_id)
        if household_id:
            stmt = stmt.where(CardDraft.household_id == household_id)
        rows = list(session.scalars(stmt).all())
        return {"drafts": [_serialize_draft(d) for d in rows]}

    @app.post("/api/drafts", status_code=201)
    def api_create_draft(
        payload: CardDraftCreate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        _validate_xor_target(payload.person_id, payload.household_id)
        if payload.person_id:
            if session.scalars(select(Person).where(Person.id == payload.person_id)).first() is None:
                raise HTTPException(status_code=404, detail="Person not found in workspace.")
        if payload.household_id:
            if session.scalars(select(Household).where(Household.id == payload.household_id)).first() is None:
                raise HTTPException(status_code=404, detail="Household not found in workspace.")
        if payload.signer_group_id:
            _validate_workspace_signer_group(session, payload.signer_group_id)

        fields_set = payload.model_fields_set
        _, resolved_photo_id = _resolve_photo_asset_id_alias(
            payload.photo_media_asset_id,
            payload.media_asset_id,
            photo_set="photo_media_asset_id" in fields_set,
            media_set="media_asset_id" in fields_set,
        )
        if resolved_photo_id:
            _validate_workspace_media_asset(session, resolved_photo_id)
        try:
            clean_layout = card_renderer.validate_photo_layout(payload.photo_layout)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        if payload.to_addrs is None:
            to_addrs = _default_to_addrs_for_target(
                session,
                person_id=payload.person_id,
                household_id=payload.household_id,
            )
        else:
            to_addrs = [str(a).strip() for a in payload.to_addrs if str(a).strip()]

        now = utc_now()
        draft = CardDraft(
            workspace_id=session.workspace_id,
            slug=payload.slug.strip(),
            campaign_item_id=payload.campaign_item_id,
            person_id=payload.person_id,
            household_id=payload.household_id,
            signer_group_id=payload.signer_group_id,
            photo_media_asset_id=resolved_photo_id,
            photo_layout=clean_layout,
            photo_caption=payload.photo_caption,
            occasion_type=payload.occasion_type.strip() or "holiday",
            template=payload.template.strip() or "holiday-classic",
            to_addrs_json=json.dumps(to_addrs, ensure_ascii=False),
            subject=payload.subject,
            title=payload.title,
            subtitle=payload.subtitle,
            salutation=payload.salutation,
            paragraphs_json=json.dumps(payload.paragraphs, ensure_ascii=False),
            closing=payload.closing,
            include_signature_image=payload.include_signature_image,
            footer_style=payload.footer_style,
            created_at=now,
            updated_at=now,
        )
        session.add(draft)
        _handle_db_commit(session)
        return {"draft": _serialize_draft(draft)}

    @app.get("/api/drafts/{draft_id}")
    def api_get_draft(
        draft_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        draft = session.scalars(select(CardDraft).where(CardDraft.id == draft_id)).first()
        if draft is None:
            raise HTTPException(status_code=404, detail="Card draft not found.")
        return {"draft": _serialize_draft(draft)}

    @app.patch("/api/drafts/{draft_id}")
    @app.put("/api/drafts/{draft_id}")
    def api_update_draft(
        draft_id: str,
        payload: CardDraftUpdate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        draft = session.scalars(select(CardDraft).where(CardDraft.id == draft_id)).first()
        if draft is None:
            raise HTTPException(status_code=404, detail="Card draft not found.")
        updates = payload.model_dump(exclude_unset=True)
        new_person_id = updates.get("person_id", draft.person_id)
        new_household_id = updates.get("household_id", draft.household_id)
        _validate_xor_target(new_person_id, new_household_id)
        if "person_id" in updates and updates["person_id"]:
            if session.scalars(select(Person).where(Person.id == updates["person_id"])).first() is None:
                raise HTTPException(status_code=404, detail="Person not found in workspace.")
        if "household_id" in updates and updates["household_id"]:
            if session.scalars(select(Household).where(Household.id == updates["household_id"])).first() is None:
                raise HTTPException(status_code=404, detail="Household not found in workspace.")
        if "signer_group_id" in updates and updates["signer_group_id"]:
            _validate_workspace_signer_group(session, updates["signer_group_id"])

        photo_set = "photo_media_asset_id" in updates
        media_set = "media_asset_id" in updates
        if photo_set or media_set:
            _, resolved_photo_id = _resolve_photo_asset_id_alias(
                updates.pop("photo_media_asset_id", None),
                updates.pop("media_asset_id", None),
                photo_set=photo_set,
                media_set=media_set,
            )
            if resolved_photo_id:
                _validate_workspace_media_asset(session, resolved_photo_id)
            draft.photo_media_asset_id = resolved_photo_id

        if "photo_layout" in updates:
            try:
                updates["photo_layout"] = card_renderer.validate_photo_layout(updates["photo_layout"])
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None

        for field_name, val in updates.items():
            if field_name == "to_addrs":
                clean = [str(a).strip() for a in (val or []) if str(a).strip()]
                draft.to_addrs_json = json.dumps(clean, ensure_ascii=False)
            elif field_name == "paragraphs":
                draft.paragraphs_json = json.dumps(list(val or []), ensure_ascii=False)
            else:
                setattr(draft, field_name, val)
        draft.updated_at = utc_now()
        _handle_db_commit(session)
        return {"draft": _serialize_draft(draft)}

    @app.delete("/api/drafts/{draft_id}")
    def api_delete_draft(
        draft_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        draft = session.scalars(select(CardDraft).where(CardDraft.id == draft_id)).first()
        if draft is None:
            raise HTTPException(status_code=404, detail="Card draft not found.")
        session.delete(draft)
        _handle_db_commit(session)
        return {"deleted": True, "id": draft_id}

    # -----------------------------------------------------------------------
    # Interactions & InteractionParticipants
    # -----------------------------------------------------------------------

    @app.get("/api/interactions")
    def api_list_interactions(
        person_id: str | None = None,
        interaction_type: str = "",
        limit: int = Query(default=200, ge=1, le=1000),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        stmt = select(Interaction).order_by(Interaction.occurred_at.desc(), Interaction.id.desc())
        if person_id:
            stmt = stmt.join(
                InteractionParticipant,
                InteractionParticipant.interaction_id == Interaction.id,
            ).where(InteractionParticipant.person_id == person_id)
        if interaction_type.strip():
            stmt = stmt.where(Interaction.interaction_type == interaction_type.strip())
        interactions = list(session.scalars(stmt.limit(limit)).all())

        inter_ids = [i.id for i in interactions]
        parts_map: dict[str, list[tuple[InteractionParticipant, Person | None]]] = {
            iid: [] for iid in inter_ids
        }
        if inter_ids:
            parts = list(
                session.scalars(
                    select(InteractionParticipant)
                    .where(InteractionParticipant.interaction_id.in_(inter_ids))
                    .order_by(InteractionParticipant.created_at.asc(), InteractionParticipant.id.asc())
                ).all()
            )
            pids = {p.person_id for p in parts}
            people_by_id = (
                {p.id: p for p in session.scalars(select(Person).where(Person.id.in_(pids))).all()}
                if pids
                else {}
            )
            for part in parts:
                parts_map.setdefault(part.interaction_id, []).append(
                    (part, people_by_id.get(part.person_id))
                )

        return {
            "interactions": [
                _serialize_interaction(inter, parts_map.get(inter.id, []))
                for inter in interactions
            ]
        }

    @app.post("/api/interactions", status_code=201)
    def api_create_interaction(
        payload: InteractionCreate,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        participant_ids: list[str] = []
        seen: set[str] = set()
        for pid in payload.participant_person_ids:
            clean = pid.strip()
            if clean and clean not in seen:
                seen.add(clean)
                participant_ids.append(clean)
        for pid in resolve_target_person_ids(
            session,
            person_id=payload.person_id,
            household_id=payload.household_id,
        ):
            if pid not in seen:
                seen.add(pid)
                participant_ids.append(pid)

        if not participant_ids:
            raise HTTPException(
                status_code=422,
                detail="At least one participant person_id or household_id with members is required.",
            )

        people = list(session.scalars(select(Person).where(Person.id.in_(participant_ids))).all())
        people_by_id = {p.id: p for p in people}
        if len(people_by_id) != len(participant_ids):
            raise HTTPException(status_code=404, detail="One or more participant people not found in workspace.")

        occurred_at = _as_utc(payload.occurred_at) or utc_now()
        now = utc_now()
        inter = Interaction(
            workspace_id=session.workspace_id,
            interaction_type=payload.interaction_type.strip(),
            direction=payload.direction.strip() or "outbound",
            subject=payload.subject,
            summary=payload.summary,
            occurred_at=occurred_at,
            created_at=now,
            updated_at=now,
        )
        session.add(inter)
        session.flush()

        part_pairs: list[tuple[InteractionParticipant, Person | None]] = []
        for pid in participant_ids:
            person = people_by_id[pid]
            part = InteractionParticipant(
                workspace_id=session.workspace_id,
                interaction_id=inter.id,
                person_id=pid,
                role="participant",
                created_at=now,
            )
            session.add(part)
            part_pairs.append((part, person))
            if person.last_contacted_at is None or occurred_at > _as_utc(person.last_contacted_at):  # type: ignore[operator]
                person.last_contacted_at = occurred_at
                person.updated_at = now

        _handle_db_commit(session)
        return {"interaction": _serialize_interaction(inter, part_pairs)}

    # -----------------------------------------------------------------------
    # Send, Scheduled Jobs, and Sent Messages
    # -----------------------------------------------------------------------

    def _prepare_card_email_from_request(
        session: WorkspaceScopedSession,
        payload: SendOrScheduleRequest,
    ) -> tuple[
        Any,
        dict[str, Any],
        str,
        str,
        str,
        list[str],
        CardDraft | None,
        str | None,
        str | None,
    ]:
        mode = payload.mode.strip().lower()
        if mode not in ("live", "test"):
            raise HTTPException(status_code=422, detail="mode must be 'live' or 'test'.")

        ws = session.scalars(select(Workspace).where(Workspace.id == session.workspace_id)).first()
        profile = _workspace_profile_dict(ws, cfg_mod.load_profile(paths))
        location = str(profile.get("location") or "")

        draft: CardDraft | None = None
        if payload.draft_id:
            draft = session.scalars(select(CardDraft).where(CardDraft.id == payload.draft_id)).first()
            if draft is None:
                raise HTTPException(status_code=404, detail="Card draft not found.")

        person_id = payload.person_id if payload.person_id is not None else (draft.person_id if draft else None)
        household_id = (
            payload.household_id
            if payload.household_id is not None
            else (draft.household_id if draft else None)
        )
        if person_id and household_id:
            raise HTTPException(
                status_code=422,
                detail="Cannot specify both person_id and household_id.",
            )
        if person_id:
            if session.scalars(select(Person).where(Person.id == person_id)).first() is None:
                raise HTTPException(status_code=404, detail="Person not found in workspace.")
        if household_id:
            if session.scalars(select(Household).where(Household.id == household_id)).first() is None:
                raise HTTPException(status_code=404, detail="Household not found in workspace.")

        if payload.note is not None:
            raw_note = dict(payload.note)
        elif draft is not None:
            raw_note = {
                "slug": draft.slug,
                "template": draft.template,
                "subject": draft.subject,
                "title": draft.title,
                "subtitle": draft.subtitle,
                "salutation": draft.salutation,
                "paragraphs": _parse_json_list(draft.paragraphs_json),
                "closing": draft.closing,
                "include_signature_image": bool(draft.include_signature_image),
                "footer_style": draft.footer_style,
            }
        else:
            raise HTTPException(status_code=422, detail="Either draft_id or note payload is required.")

        signer_group_id = (
            payload.signer_group_id
            if payload.signer_group_id is not None
            else (
                raw_note.get("signer_group_id")
                if "signer_group_id" in raw_note
                else (draft.signer_group_id if draft is not None else None)
            )
        )
        photo_media_asset_id = (
            payload.photo_media_asset_id
            if payload.photo_media_asset_id is not None
            else (
                payload.media_asset_id
                if payload.media_asset_id is not None
                else (
                    raw_note.get("photo_media_asset_id")
                    if "photo_media_asset_id" in raw_note
                    else (
                        raw_note.get("media_asset_id")
                        if "media_asset_id" in raw_note
                        else (draft.photo_media_asset_id if draft is not None else None)
                    )
                )
            )
        )
        photo_layout = (
            payload.photo_layout
            if payload.photo_layout is not None
            else (
                raw_note.get("photo_layout")
                if "photo_layout" in raw_note
                else (draft.photo_layout if draft is not None else "none")
            )
        )
        photo_caption = (
            payload.photo_caption
            if payload.photo_caption is not None
            else (
                raw_note.get("photo_caption")
                if "photo_caption" in raw_note
                else (draft.photo_caption if draft is not None else "")
            )
        )

        if signer_group_id:
            _validate_workspace_signer_group(session, str(signer_group_id))
        if photo_media_asset_id:
            _validate_workspace_media_asset(session, str(photo_media_asset_id))

        from_email = str(payload.from_email or profile.get("from_email") or "").strip()
        from_name = str(payload.from_name or profile.get("from_name") or "").strip()

        try:
            clean_layout = card_renderer.validate_photo_layout(str(photo_layout or "none"))
            note = mailer.normalize_note(
                raw_note,
                validate_slug_strict=False,
                default_footer=str(profile.get("default_footer") or "personal"),
            )
            template = mailer.get_template(
                note["template"],
                paths.templates_dir,
                location=location,
            )
            if mode == "test":
                addr_list = [mailer.validate_email_address(from_email, "from_email")]
            else:
                if payload.to_addrs is not None:
                    addr_list = mailer.parse_email_list(payload.to_addrs, "to")
                    if not addr_list:
                        raise ValueError("At least one recipient email address is required.")
                elif payload.to:
                    addr_list = mailer.parse_email_list(payload.to, "to")
                    if not addr_list:
                        raise ValueError("Recipient email (to) is required for live send.")
                elif draft is not None:
                    snap = _parse_json_list(draft.to_addrs_json)
                    addr_list = mailer.parse_email_list([str(a) for a in snap], "to")
                    if not addr_list:
                        raise ValueError("Draft has no recipient email addresses in to_addrs.")
                else:
                    raise ValueError("Recipient email address is required for live send.")
            bcc_addrs = mailer.parse_email_list(payload.bcc, "bcc")
            signer_group_data = (
                card_renderer.load_signer_group_render_data(
                    session,
                    str(signer_group_id),
                    resolved_media_store,
                )
                if signer_group_id
                else None
            )
            photo_data = (
                card_renderer.load_photo_render_data(
                    session,
                    str(photo_media_asset_id),
                    resolved_media_store,
                    caption_override=str(photo_caption or ""),
                )
                if photo_media_asset_id and clean_layout != "none"
                else None
            )
            msg = card_renderer.build_card_message(
                note,
                template,
                profile,
                to_addrs=addr_list,
                from_email=from_email,
                from_name=from_name,
                signer_group=signer_group_data,
                photo=photo_data,
                photo_layout=clean_layout,
                photo_caption=str(photo_caption or ""),
                fallback_signature_png=cfg_mod.resolve_signature_png(paths, profile),
                assets_dir=paths.assets_dir,
                omit_private_footer=bool(payload.omit_private_footer),
            )
        except card_renderer.UnsafeUrlError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except (FileNotFoundError, BlobNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        return msg, note, template["id"], from_email, from_name, bcc_addrs, draft, person_id, household_id

    @app.post("/api/send")
    async def api_send_email(
        payload: SendOrScheduleRequest,
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        def _do_send_sync() -> dict[str, Any]:
            with open_workspace_session(resolved_engine, ctx.workspace_id) as session:
                mail_rl_hook = getattr(app.state, "mail_rate_limit_hook", None)
                if mail_rl_hook is not None:
                    mail_rl_hook(session, ctx)
                (
                    msg,
                    note,
                    template_id,
                    _from_email,
                    _from_name,
                    bcc_addrs,
                    draft,
                    person_id,
                    household_id,
                ) = _prepare_card_email_from_request(session, payload)
                is_test = payload.mode.strip().lower() == "test"
                try:
                    sent_msg = resolved_mail_transport.send_message(
                        session,
                        msg,
                        bcc_addrs=bcc_addrs,
                        credential_id=payload.credential_id,
                        card_draft_id=draft.id if draft is not None else None,
                        person_id=person_id,
                        household_id=household_id,
                        slug=note.get("slug", ""),
                        template=template_id,
                        is_test=is_test,
                        commit=False,
                    )
                except MailTransportError as exc:
                    raise HTTPException(status_code=502, detail=redact_job_error(str(exc))) from None

                interaction = None
                part_pairs: list[tuple[InteractionParticipant, Person | None]] = []
                if not is_test:
                    interaction = record_sent_email_interaction(session, sent_msg)
                    if interaction is not None:
                        parts = list(
                            session.scalars(
                                select(InteractionParticipant).where(
                                    InteractionParticipant.interaction_id == interaction.id
                                )
                            ).all()
                        )
                        pids = [p.person_id for p in parts]
                        people_by_id = (
                            {
                                p.id: p
                                for p in session.scalars(select(Person).where(Person.id.in_(pids))).all()
                            }
                            if pids
                            else {}
                        )
                        part_pairs = [(p, people_by_id.get(p.person_id)) for p in parts]
                    if draft is not None and draft.campaign_item_id:
                        ci = session.scalars(
                            select(CampaignItem).where(CampaignItem.id == draft.campaign_item_id)
                        ).first()
                        if ci is not None:
                            ci.decision = "Sent"
                            ci.sent_on = (_as_utc(sent_msg.sent_at) or utc_now()).date().isoformat()
                _handle_db_commit(session)
                return {
                    "ok": True,
                    "sent_message": _serialize_sent_message(sent_msg),
                    "interaction": _serialize_interaction(interaction, part_pairs)
                    if interaction is not None
                    else None,
                }

        return await asyncio.to_thread(_do_send_sync)

    @app.get("/api/scheduled-jobs")
    @app.get("/api/scheduled")
    def api_list_scheduled_jobs(
        status: str = "",
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        stmt = select(ScheduledJob).order_by(ScheduledJob.send_at.asc(), ScheduledJob.id.asc())
        if status.strip():
            stmt = stmt.where(ScheduledJob.status == status.strip())
        jobs = list(session.scalars(stmt).all())
        return {"jobs": [_serialize_scheduled_job(j) for j in jobs]}

    @app.post("/api/scheduled-jobs", status_code=201)
    @app.post("/api/scheduled", status_code=201)
    def api_create_scheduled_job(
        payload: SendOrScheduleRequest,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        mail_rl_hook = getattr(app.state, "mail_rate_limit_hook", None)
        if mail_rl_hook is not None:
            mail_rl_hook(session, ctx)
        if not payload.send_at or not payload.send_at.strip():
            raise HTTPException(status_code=422, detail="send_at ISO-8601 timestamp is required.")
        try:
            send_at_dt = mailer.parse_iso_utc(payload.send_at)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        (
            msg,
            note,
            template_id,
            from_email,
            from_name,
            bcc_addrs,
            draft,
            person_id,
            household_id,
        ) = _prepare_card_email_from_request(session, payload)
        is_test = payload.mode.strip().lower() == "test"

        job_id = new_id()
        blob_key = resolved_media_store.put_blob(
            session.workspace_id,
            f"scheduled/{job_id}.eml",
            msg.as_bytes(),
            content_type="message/rfc822",
        )
        now = utc_now()
        job = ScheduledJob(
            id=job_id,
            workspace_id=session.workspace_id,
            card_draft_id=draft.id if draft is not None else None,
            person_id=person_id,
            household_id=household_id,
            slug=note.get("slug", ""),
            status="scheduled",
            send_at=send_at_dt,
            template=template_id,
            from_email=from_email,
            from_name=from_name,
            to_addr=str(msg.get("To", "")),
            bcc_json=json.dumps(bcc_addrs, ensure_ascii=False),
            subject=str(msg.get("Subject", "")),
            is_test=is_test,
            eml_blob_key=blob_key,
            note_json=json.dumps(note, ensure_ascii=False),
            created_at=now,
            updated_at=now,
        )
        session.add(job)
        if not is_test and draft is not None and draft.campaign_item_id:
            ci = session.scalars(
                select(CampaignItem).where(CampaignItem.id == draft.campaign_item_id)
            ).first()
            if ci is not None:
                ci.decision = "Scheduled"
                ci.updated_at = now
        try:
            _handle_db_commit(session)
        except Exception:
            try:
                resolved_media_store.delete_blob(session.workspace_id, blob_key)
            except Exception:
                pass
            raise
        return {"ok": True, "job": _serialize_scheduled_job(job)}

    @app.get("/api/scheduled-jobs/{job_id}")
    def api_get_scheduled_job(
        job_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        job = session.scalars(select(ScheduledJob).where(ScheduledJob.id == job_id)).first()
        if job is None:
            raise HTTPException(status_code=404, detail="Scheduled job not found.")
        return {"job": _serialize_scheduled_job(job)}

    @app.post("/api/scheduled-jobs/{job_id}/cancel")
    @app.post("/api/scheduled/{job_id}/cancel")
    def api_cancel_scheduled_job(
        job_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        job = session.scalars(select(ScheduledJob).where(ScheduledJob.id == job_id)).first()
        if job is None:
            raise HTTPException(status_code=404, detail="Scheduled job not found.")
        if job.status != "scheduled":
            raise HTTPException(
                status_code=409,
                detail=f"Cannot cancel scheduled job in status {job.status!r}.",
            )
        now = utc_now()
        job.status = "cancelled"
        job.cancelled_at = now
        job.updated_at = now
        _handle_db_commit(session)
        return {"ok": True, "job": _serialize_scheduled_job(job)}

    @app.get("/api/sent-messages")
    @app.get("/api/history")
    def api_list_sent_messages(
        person_id: str | None = None,
        household_id: str | None = None,
        limit: int = Query(default=200, ge=1, le=1000),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        stmt = select(SentMessage).order_by(SentMessage.sent_at.desc(), SentMessage.id.desc())
        if person_id:
            stmt = stmt.where(SentMessage.person_id == person_id)
        if household_id:
            stmt = stmt.where(SentMessage.household_id == household_id)
        rows = list(session.scalars(stmt.limit(limit)).all())
        return {"sent_messages": [_serialize_sent_message(r) for r in rows]}

    @app.get("/api/sent-messages/{message_id}")
    def api_get_sent_message(
        message_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        row = session.scalars(select(SentMessage).where(SentMessage.id == message_id)).first()
        if row is None:
            raise HTTPException(status_code=404, detail="Sent message not found.")
        return {"sent_message": _serialize_sent_message(row)}

    @app.delete("/api/sent-messages/{message_id}")
    def api_delete_sent_message(
        message_id: str,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to delete sent message archives.")
        row = session.scalars(select(SentMessage).where(SentMessage.id == message_id)).first()
        if row is None:
            raise HTTPException(status_code=404, detail="Sent message not found.")
        session.delete(row)
        _handle_db_commit(session)
        return {"deleted": True, "id": message_id}

    # -----------------------------------------------------------------------
    # .xlsx Import and Export
    # -----------------------------------------------------------------------

    @app.post("/api/xlsx/import")
    async def api_import_xlsx(
        file: UploadFile = File(...),
        overwrite: bool = Query(default=False),
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        filename = (file.filename or "").strip()
        if filename and not filename.lower().endswith(".xlsx"):
            raise HTTPException(status_code=400, detail="Only .xlsx workbooks are supported.")
        raw = await file.read(max_xlsx_bytes + 1)
        if not raw:
            raise HTTPException(status_code=400, detail="Uploaded .xlsx file is empty.")
        if len(raw) > max_xlsx_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded workbook exceeds maximum size of {max_xlsx_bytes} bytes.",
            )
        if not raw.startswith(b"PK\x03\x04"):
            raise HTTPException(status_code=400, detail="Uploaded file is not a valid .xlsx archive.")

        def _do_import_sync() -> dict[str, Any]:
            with open_workspace_session(resolved_engine, ctx.workspace_id) as session:
                with tempfile.TemporaryDirectory() as td:
                    tmp_xlsx = Path(td) / "upload.xlsx"
                    tmp_xlsx.write_bytes(raw)
                    try:
                        return xlsx_io.import_workspace_workbook(
                            tmp_xlsx,
                            session,
                            overwrite_existing=overwrite,
                            commit=True,
                            scope_new_ids=is_hosted_mode,
                        )
                    except Exception as exc:
                        session.rollback()
                        raise HTTPException(
                            status_code=400,
                            detail=f"Failed to import .xlsx: {exc}",
                        ) from None

        stats = await asyncio.to_thread(_do_import_sync)
        return {"ok": True, "stats": stats}

    @app.get("/api/xlsx/export")
    @app.get("/api/export.xlsx")
    def api_export_xlsx(
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> Response:
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "export.xlsx"
            xlsx_io.export_workspace_workbook(session, out_file)
            raw_xlsx = out_file.read_bytes()
        today = utc_now().strftime("%Y%m%d")
        return Response(
            content=raw_xlsx,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f'attachment; filename="perennote-export-{today}.xlsx"',
                "Cache-Control": "no-store",
            },
        )

    # -----------------------------------------------------------------------
    # LLM backends CRUD, writing-style profiles, and async generation jobs
    # -----------------------------------------------------------------------

    def _validate_backend_fields(
        *,
        driver_type: str,
        model: str,
        base_url: str,
    ) -> tuple[str, str, str]:
        try:
            norm_driver = llm_providers.validate_driver_type(driver_type)
        except llm_providers.LLMConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        if norm_driver in llm_providers.LOCAL_CLI_DRIVERS:
            if not _local_cli_allowed():
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "Local CLI LLM backends are permitted only when PERENNOTE_MODE=solo."
                    ),
                )
            try:
                norm_model = llm_providers.validate_model_name(model, required=False)
            except llm_providers.LLMConfigError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
            return norm_driver, norm_model, ""

        try:
            norm_model = llm_providers.validate_model_name(model, required=True)
        except llm_providers.LLMConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        effective_url = (base_url or "").strip()
        if norm_driver == "anthropic" and not effective_url:
            effective_url = llm_providers.DEFAULT_ANTHROPIC_BASE_URL
        if not effective_url:
            raise HTTPException(
                status_code=422,
                detail=f"base_url is required for {norm_driver} backend.",
            )

        public_only = not _local_cli_allowed()
        try:
            net_guard.validate_outbound_url(
                effective_url,
                mode=perennote_mode,
                require_public=public_only,
                resolve_dns=(public_only or net_guard_resolver is not None),
                resolver=net_guard_resolver,
            )
        except net_guard.NetGuardError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        return norm_driver, norm_model, effective_url.rstrip("/")

    @app.get("/api/llm-capabilities")
    def api_llm_capabilities(
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        return _llm_capabilities_for_session(session)

    @app.get("/api/llm-backends")
    def api_list_llm_backends(
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        rows = list(
            session.scalars(
                select(LLMBackend).order_by(
                    LLMBackend.is_default.desc(),
                    LLMBackend.name.asc(),
                    LLMBackend.created_at.asc(),
                )
            ).all()
        )
        return {
            "backends": [_serialize_llm_backend(b) for b in rows],
            "capabilities": _llm_capabilities_for_session(session),
        }

    @app.post("/api/llm-backends", status_code=201)
    def api_create_llm_backend(
        payload: LLMBackendCreate,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to configure LLM backends.")
        norm_driver, norm_model, norm_url = _validate_backend_fields(
            driver_type=payload.driver_type,
            model=payload.model,
            base_url=payload.base_url,
        )
        clean_name = payload.name.strip()
        if not clean_name:
            raise HTTPException(status_code=422, detail="Backend name must not be empty.")

        raw_key = (payload.api_key or "").strip()
        if norm_driver == "anthropic" and not raw_key:
            raise HTTPException(
                status_code=422,
                detail="Anthropic Messages backend requires an API key.",
            )

        now = utc_now()
        cred_id: str | None = None
        if norm_driver in llm_providers.HTTP_API_DRIVERS and raw_key:
            kr = _resolve_key_ring()
            cred_id = new_id()
            key_ver, env_json = crypto_mod.encrypt_json(
                {"api_key": raw_key},
                workspace_id=ctx.workspace_id,
                credential_id=cred_id,
                purpose=LLM_API_KEY_CREDENTIAL_PURPOSE,
                key_ring=kr,
            )
            session.add(
                WorkspaceCredential(
                    id=cred_id,
                    workspace_id=ctx.workspace_id,
                    purpose=LLM_API_KEY_CREDENTIAL_PURPOSE,
                    label=f"LLM Backend: {clean_name}"[:255],
                    key_version=key_ver,
                    ciphertext=env_json,
                    metadata_json=json.dumps({"driver_type": norm_driver}, ensure_ascii=False),
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()

        existing_default = session.scalars(
            select(LLMBackend).where(
                LLMBackend.enabled.is_(True),
                LLMBackend.is_default.is_(True),
            )
        ).first()
        make_default = bool(payload.enabled) and (
            bool(payload.is_default) or existing_default is None
        )
        if make_default:
            for other in session.scalars(
                select(LLMBackend).where(LLMBackend.is_default.is_(True))
            ).all():
                other.is_default = False
                other.updated_at = now

        backend = LLMBackend(
            workspace_id=ctx.workspace_id,
            name=clean_name,
            driver_type=norm_driver,
            model=norm_model,
            base_url=norm_url,
            credential_id=cred_id,
            config_json=json.dumps(payload.config or {}, ensure_ascii=False),
            is_default=make_default,
            enabled=bool(payload.enabled),
            created_at=now,
            updated_at=now,
        )
        session.add(backend)
        _handle_db_commit(session)
        return {
            "backend": _serialize_llm_backend(backend),
            "capabilities": _llm_capabilities_for_session(session),
        }

    @app.get("/api/llm-backends/{backend_id}")
    def api_get_llm_backend(
        backend_id: str,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        backend = session.scalars(select(LLMBackend).where(LLMBackend.id == backend_id)).first()
        if backend is None:
            raise HTTPException(status_code=404, detail="LLM backend not found.")
        return {"backend": _serialize_llm_backend(backend)}

    @app.patch("/api/llm-backends/{backend_id}")
    @app.put("/api/llm-backends/{backend_id}")
    def api_update_llm_backend(
        backend_id: str,
        payload: LLMBackendUpdate,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to modify LLM backends.")
        backend = session.scalars(select(LLMBackend).where(LLMBackend.id == backend_id)).first()
        if backend is None:
            raise HTTPException(status_code=404, detail="LLM backend not found.")

        updates = payload.model_dump(exclude_unset=True)
        next_name = (
            str(updates["name"]).strip() if "name" in updates and updates["name"] is not None else backend.name
        )
        if not next_name:
            raise HTTPException(status_code=422, detail="Backend name must not be empty.")

        next_driver = (
            str(updates["driver_type"])
            if "driver_type" in updates and updates["driver_type"] is not None
            else backend.driver_type
        )
        next_model = (
            str(updates["model"])
            if "model" in updates and updates["model"] is not None
            else backend.model
        )
        next_base_url = (
            str(updates["base_url"])
            if "base_url" in updates and updates["base_url"] is not None
            else backend.base_url
        )
        norm_driver, norm_model, norm_url = _validate_backend_fields(
            driver_type=next_driver,
            model=next_model,
            base_url=next_base_url,
        )

        now = utc_now()
        cred_to_delete: str | None = None

        if norm_driver in llm_providers.LOCAL_CLI_DRIVERS:
            if backend.credential_id:
                cred_to_delete = backend.credential_id
                backend.credential_id = None
        else:
            api_key_provided = "api_key" in updates and updates["api_key"] is not None
            clear_requested = bool(updates.get("clear_api_key")) or (
                api_key_provided and str(updates["api_key"]).strip() == ""
            )
            if clear_requested:
                if norm_driver == "anthropic":
                    raise HTTPException(
                        status_code=422,
                        detail="Anthropic Messages backend requires an API key.",
                    )
                if backend.credential_id:
                    cred_to_delete = backend.credential_id
                    backend.credential_id = None
            elif api_key_provided:
                raw_key = str(updates["api_key"]).strip()
                kr = _resolve_key_ring()
                if backend.credential_id:
                    cred = session.scalars(
                        select(WorkspaceCredential).where(
                            WorkspaceCredential.id == backend.credential_id,
                            WorkspaceCredential.purpose == LLM_API_KEY_CREDENTIAL_PURPOSE,
                        )
                    ).first()
                    if cred is not None:
                        key_ver, env_json = crypto_mod.encrypt_json(
                            {"api_key": raw_key},
                            workspace_id=ctx.workspace_id,
                            credential_id=cred.id,
                            purpose=LLM_API_KEY_CREDENTIAL_PURPOSE,
                            key_ring=kr,
                        )
                        cred.key_version = key_ver
                        cred.ciphertext = env_json
                        cred.label = f"LLM Backend: {next_name}"[:255]
                        cred.updated_at = now
                    else:
                        new_cid = new_id()
                        key_ver, env_json = crypto_mod.encrypt_json(
                            {"api_key": raw_key},
                            workspace_id=ctx.workspace_id,
                            credential_id=new_cid,
                            purpose=LLM_API_KEY_CREDENTIAL_PURPOSE,
                            key_ring=kr,
                        )
                        session.add(
                            WorkspaceCredential(
                                id=new_cid,
                                workspace_id=ctx.workspace_id,
                                purpose=LLM_API_KEY_CREDENTIAL_PURPOSE,
                                label=f"LLM Backend: {next_name}"[:255],
                                key_version=key_ver,
                                ciphertext=env_json,
                                metadata_json=json.dumps(
                                    {"driver_type": norm_driver}, ensure_ascii=False
                                ),
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        session.flush()
                        backend.credential_id = new_cid
                else:
                    new_cid = new_id()
                    key_ver, env_json = crypto_mod.encrypt_json(
                        {"api_key": raw_key},
                        workspace_id=ctx.workspace_id,
                        credential_id=new_cid,
                        purpose=LLM_API_KEY_CREDENTIAL_PURPOSE,
                        key_ring=kr,
                    )
                    session.add(
                        WorkspaceCredential(
                            id=new_cid,
                            workspace_id=ctx.workspace_id,
                            purpose=LLM_API_KEY_CREDENTIAL_PURPOSE,
                            label=f"LLM Backend: {next_name}"[:255],
                            key_version=key_ver,
                            ciphertext=env_json,
                            metadata_json=json.dumps(
                                {"driver_type": norm_driver}, ensure_ascii=False
                            ),
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    session.flush()
                    backend.credential_id = new_cid

            if norm_driver == "anthropic" and not backend.credential_id:
                raise HTTPException(
                    status_code=422,
                    detail="Anthropic Messages backend requires an API key.",
                )

        backend.name = next_name
        backend.driver_type = norm_driver
        backend.model = norm_model
        backend.base_url = norm_url
        if "config" in updates and updates["config"] is not None:
            backend.config_json = json.dumps(updates["config"], ensure_ascii=False)
        if "enabled" in updates and updates["enabled"] is not None:
            backend.enabled = bool(updates["enabled"])
            if not backend.enabled:
                backend.is_default = False

        if updates.get("is_default") is True:
            if not backend.enabled:
                raise HTTPException(
                    status_code=422,
                    detail="Cannot mark a disabled LLM backend as default.",
                )
            for other in session.scalars(
                select(LLMBackend).where(
                    LLMBackend.id != backend.id,
                    LLMBackend.is_default.is_(True),
                )
            ).all():
                other.is_default = False
                other.updated_at = now
            backend.is_default = True
        elif updates.get("is_default") is False:
            backend.is_default = False

        backend.updated_at = now
        session.flush()

        if cred_to_delete is not None:
            old_cred = session.scalars(
                select(WorkspaceCredential).where(WorkspaceCredential.id == cred_to_delete)
            ).first()
            if old_cred is not None:
                session.delete(old_cred)

        _handle_db_commit(session)
        return {
            "backend": _serialize_llm_backend(backend),
            "capabilities": _llm_capabilities_for_session(session),
        }

    @app.delete("/api/llm-backends/{backend_id}")
    def api_delete_llm_backend(
        backend_id: str,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to delete LLM backends.")
        backend = session.scalars(select(LLMBackend).where(LLMBackend.id == backend_id)).first()
        if backend is None:
            raise HTTPException(status_code=404, detail="LLM backend not found.")

        old_cred_id = backend.credential_id
        was_default = bool(backend.is_default)
        now = utc_now()

        # Preserve historical generation_jobs while satisfying composite RESTRICT FK.
        session.execute(
            update(GenerationJob)
            .where(GenerationJob.llm_backend_id == backend.id)
            .values(llm_backend_id=None, updated_at=now)
        )
        session.delete(backend)
        session.flush()

        if old_cred_id is not None:
            old_cred = session.scalars(
                select(WorkspaceCredential).where(WorkspaceCredential.id == old_cred_id)
            ).first()
            if old_cred is not None:
                session.delete(old_cred)

        if was_default:
            replacement = session.scalars(
                select(LLMBackend)
                .where(LLMBackend.enabled.is_(True))
                .order_by(LLMBackend.created_at.asc(), LLMBackend.id.asc())
                .limit(1)
            ).first()
            if replacement is not None:
                replacement.is_default = True
                replacement.updated_at = now

        _handle_db_commit(session)
        return {
            "deleted": True,
            "id": backend_id,
            "capabilities": _llm_capabilities_for_session(session),
        }

    # Writing-style profiles and solo-only Markdown import/export

    @app.get("/api/writing-style")
    def api_get_writing_style(
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        ws = session.scalars(select(Workspace).where(Workspace.id == ctx.workspace_id)).first()
        groups = list(
            session.scalars(
                select(SignerGroup).order_by(
                    SignerGroup.is_default.desc(),
                    SignerGroup.name.asc(),
                    SignerGroup.id.asc(),
                )
            ).all()
        )
        return {
            "writing_style_md": ws.writing_style_md if ws is not None else "",
            "solo_markdown_io_allowed": _local_cli_allowed(),
            "signer_group_styles": [
                {
                    "signer_group_id": g.id,
                    "name": g.name,
                    "is_default": bool(g.is_default),
                    "style_notes_md": g.style_notes_md,
                }
                for g in groups
            ],
        }

    @app.put("/api/writing-style")
    @app.patch("/api/writing-style")
    def api_update_writing_style(
        payload: WritingStyleUpdate,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        raw_bytes = payload.writing_style_md.encode("utf-8")
        if len(raw_bytes) > MAX_WRITING_STYLE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Writing-style profile exceeds maximum size ({MAX_WRITING_STYLE_BYTES} bytes).",
            )
        ws = session.scalars(select(Workspace).where(Workspace.id == ctx.workspace_id)).first()
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        ws.writing_style_md = payload.writing_style_md
        ws.updated_at = utc_now()
        _handle_db_commit(session)
        return {"ok": True, "writing_style_md": ws.writing_style_md}

    @app.put("/api/signer-groups/{group_id}/style-notes")
    @app.patch("/api/signer-groups/{group_id}/style-notes")
    def api_update_signer_group_style_notes(
        group_id: str,
        payload: SignerGroupStyleNotesUpdate,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        raw_bytes = payload.style_notes_md.encode("utf-8")
        if len(raw_bytes) > MAX_WRITING_STYLE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Signer-group style notes exceed maximum size ({MAX_WRITING_STYLE_BYTES} bytes).",
            )
        group = session.scalars(select(SignerGroup).where(SignerGroup.id == group_id)).first()
        if group is None:
            raise HTTPException(status_code=404, detail="Signer group not found.")
        group.style_notes_md = payload.style_notes_md
        group.updated_at = utc_now()
        _handle_db_commit(session)
        return {
            "ok": True,
            "signer_group_id": group.id,
            "style_notes_md": group.style_notes_md,
        }

    @app.post("/api/writing-style/import")
    async def api_import_writing_style_markdown(
        request: Request,
        file: UploadFile | None = File(default=None),
        signer_group_id: str | None = Form(default=None),
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        if not _local_cli_allowed():
            raise HTTPException(
                status_code=403,
                detail="Markdown writing-style import is permitted only when PERENNOTE_MODE=solo.",
            )

        target_group_id = (
            (signer_group_id or "").strip()
            or (request.query_params.get("signer_group_id") or "").strip()
            or None
        )

        if file is not None:
            raw_bytes = await file.read(MAX_WRITING_STYLE_BYTES + 1)
        else:
            raw_bytes = await request.body()

        if len(raw_bytes) > MAX_WRITING_STYLE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Markdown file exceeds maximum size ({MAX_WRITING_STYLE_BYTES} bytes).",
            )
        if b"\x00" in raw_bytes:
            raise HTTPException(
                status_code=422,
                detail="Markdown upload contains binary NUL bytes.",
            )
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(
                status_code=422,
                detail="Markdown upload must be valid UTF-8 text.",
            ) from None

        now = utc_now()
        if target_group_id:
            group = session.scalars(
                select(SignerGroup).where(SignerGroup.id == target_group_id)
            ).first()
            if group is None:
                raise HTTPException(status_code=404, detail="Signer group not found.")
            group.style_notes_md = text
            group.updated_at = now
            _handle_db_commit(session)
            return {
                "ok": True,
                "target": "signer_group",
                "signer_group_id": group.id,
                "style_notes_md": group.style_notes_md,
                "byte_size": len(raw_bytes),
            }

        ws = session.scalars(select(Workspace).where(Workspace.id == ctx.workspace_id)).first()
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        ws.writing_style_md = text
        ws.updated_at = now
        _handle_db_commit(session)
        return {
            "ok": True,
            "target": "workspace",
            "signer_group_id": None,
            "writing_style_md": ws.writing_style_md,
            "byte_size": len(raw_bytes),
        }

    @app.get("/api/writing-style/export")
    def api_export_writing_style_markdown(
        signer_group_id: str | None = Query(default=None),
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> Response:
        if not _local_cli_allowed():
            raise HTTPException(
                status_code=403,
                detail="Markdown writing-style export is permitted only when PERENNOTE_MODE=solo.",
            )

        if signer_group_id:
            group = session.scalars(
                select(SignerGroup).where(SignerGroup.id == signer_group_id)
            ).first()
            if group is None:
                raise HTTPException(status_code=404, detail="Signer group not found.")
            content = group.style_notes_md or ""
            filename = "signer-group-style.md"
        else:
            ws = session.scalars(select(Workspace).where(Workspace.id == ctx.workspace_id)).first()
            if ws is None:
                raise HTTPException(status_code=404, detail="Workspace not found.")
            content = ws.writing_style_md or ""
            filename = "writing-style.md"

        return Response(
            content=content.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    # Async generation_jobs enqueue, status/variants read, and editable-draft apply

    @app.post("/api/generation-jobs", status_code=201)
    def api_create_generation_job(
        payload: GenerationJobCreate,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        # Validate workspace-scoped LLM backend
        backend: LLMBackend | None = None
        if payload.llm_backend_id:
            backend = session.scalars(
                select(LLMBackend).where(LLMBackend.id == payload.llm_backend_id)
            ).first()
            if backend is None:
                raise HTTPException(status_code=404, detail="LLM backend not found.")
            if not backend.enabled:
                raise HTTPException(status_code=422, detail="Selected LLM backend is disabled.")
        else:
            backend = session.scalars(
                select(LLMBackend)
                .where(LLMBackend.enabled.is_(True), LLMBackend.is_default.is_(True))
                .limit(1)
            ).first()
            if backend is None:
                enabled_list = list(
                    session.scalars(
                        select(LLMBackend)
                        .where(LLMBackend.enabled.is_(True))
                        .order_by(LLMBackend.created_at.asc())
                    ).all()
                )
                if len(enabled_list) == 1:
                    backend = enabled_list[0]
            if backend is None:
                raise HTTPException(
                    status_code=422,
                    detail="No enabled LLM backend is configured for this workspace.",
                )

        # Enforce fail-closed local CLI gating and outbound URL validation at enqueue time
        if backend.driver_type in llm_providers.LOCAL_CLI_DRIVERS:
            if not _local_cli_allowed():
                raise HTTPException(
                    status_code=403,
                    detail="Local CLI LLM execution is permitted only when PERENNOTE_MODE=solo.",
                )
        else:
            public_only = not _local_cli_allowed()
            try:
                net_guard.validate_outbound_url(
                    backend.base_url or llm_providers.DEFAULT_ANTHROPIC_BASE_URL,
                    mode=perennote_mode,
                    require_public=public_only,
                    resolve_dns=(public_only or net_guard_resolver is not None),
                    resolver=net_guard_resolver,
                )
            except net_guard.NetGuardError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None

        # Validate workspace ownership of optional card_draft, target, and signer_group
        draft: CardDraft | None = None
        if payload.card_draft_id:
            draft = session.scalars(
                select(CardDraft).where(CardDraft.id == payload.card_draft_id)
            ).first()
            if draft is None:
                raise HTTPException(status_code=404, detail="Card draft not found.")

        person_id = payload.person_id
        household_id = payload.household_id
        if person_id and household_id:
            raise HTTPException(
                status_code=422,
                detail="Specify either person_id or household_id, not both.",
            )
        if draft is not None:
            if person_id and draft.person_id and person_id != draft.person_id:
                raise HTTPException(
                    status_code=422,
                    detail="person_id does not match the specified card_draft.",
                )
            if household_id and draft.household_id and household_id != draft.household_id:
                raise HTTPException(
                    status_code=422,
                    detail="household_id does not match the specified card_draft.",
                )
            if not person_id and not household_id:
                person_id = draft.person_id
                household_id = draft.household_id

        if person_id:
            person = session.scalars(select(Person).where(Person.id == person_id)).first()
            if person is None:
                raise HTTPException(status_code=404, detail="Person not found.")
        if household_id:
            hh = session.scalars(select(Household).where(Household.id == household_id)).first()
            if hh is None:
                raise HTTPException(status_code=404, detail="Household not found.")

        signer_group_id = payload.signer_group_id or (draft.signer_group_id if draft else None)
        if signer_group_id:
            sg = session.scalars(
                select(SignerGroup).where(SignerGroup.id == signer_group_id)
            ).first()
            if sg is None:
                raise HTTPException(status_code=404, detail="Signer group not found.")

        request_snapshot = {
            "actor_user_id": ctx.user_id,
            "llm_backend_id": backend.id,
            "card_draft_id": draft.id if draft is not None else None,
            "person_id": person_id,
            "household_id": household_id,
            "signer_group_id": signer_group_id,
            "occasion_type": payload.occasion_type or (draft.occasion_type if draft else "personal"),
            "approved_context": payload.approved_context,
            "private_context": payload.private_context,
            "include_writing_style": bool(payload.include_writing_style),
            "user_guidance": payload.user_guidance,
        }

        # Explicit pre-enqueue rate-cap hook seam for Milestone 4 (90quq-hec44)
        pre_enqueue = getattr(app.state, "llm_pre_enqueue_hook", None)
        if pre_enqueue is not None:
            pre_enqueue(session, ctx.workspace_id, backend.id, request_snapshot)

        now = utc_now()
        job = GenerationJob(
            workspace_id=ctx.workspace_id,
            card_draft_id=draft.id if draft is not None else None,
            llm_backend_id=backend.id,
            status="queued",
            request_json=json.dumps(request_snapshot, ensure_ascii=False),
            variants_json="[]",
            error="",
            timeout_seconds=int(payload.timeout_seconds),
            created_at=now,
            updated_at=now,
        )
        session.add(job)
        _handle_db_commit(session)
        return {"job": _serialize_generation_job(job)}

    @app.get("/api/generation-jobs/{job_id}")
    def api_get_generation_job(
        job_id: str,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        job = session.scalars(select(GenerationJob).where(GenerationJob.id == job_id)).first()
        if job is None:
            raise HTTPException(status_code=404, detail="Generation job not found.")
        return {"job": _serialize_generation_job(job)}

    @app.post("/api/generation-jobs/{job_id}/apply")
    def api_apply_generation_variant(
        job_id: str,
        payload: ApplyGenerationVariantRequest,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        """Apply a user-chosen variant into an editable ``card_drafts`` record (never sends)."""
        job = session.scalars(select(GenerationJob).where(GenerationJob.id == job_id)).first()
        if job is None:
            raise HTTPException(status_code=404, detail="Generation job not found.")
        if job.status != "succeeded":
            raise HTTPException(
                status_code=409,
                detail=f"Cannot apply variant while generation job status is {job.status!r}.",
            )

        variants = _parse_json_list(job.variants_json)
        if payload.variant_index < 0 or payload.variant_index >= len(variants):
            raise HTTPException(
                status_code=422,
                detail=f"variant_index {payload.variant_index} is out of range for {len(variants)} variants.",
            )
        chosen = variants[payload.variant_index]
        if not isinstance(chosen, dict):
            raise HTTPException(status_code=422, detail="Stored variant payload is malformed.")

        req_data = _parse_json_obj(job.request_json)
        target_draft_id = payload.card_draft_id or job.card_draft_id
        now = utc_now()

        if target_draft_id:
            draft = session.scalars(
                select(CardDraft).where(CardDraft.id == target_draft_id)
            ).first()
            if draft is None:
                raise HTTPException(status_code=404, detail="Target card draft not found.")
            if payload.signer_group_id is not None:
                if payload.signer_group_id:
                    sg = session.scalars(
                        select(SignerGroup).where(SignerGroup.id == payload.signer_group_id)
                    ).first()
                    if sg is None:
                        raise HTTPException(status_code=404, detail="Signer group not found.")
                draft.signer_group_id = payload.signer_group_id or None
            if payload.template:
                draft.template = payload.template
            draft.subject = str(chosen.get("subject") or "")
            draft.salutation = str(chosen.get("salutation") or "")
            draft.paragraphs_json = json.dumps(
                [str(p) for p in (chosen.get("paragraphs") or [])],
                ensure_ascii=False,
            )
            draft.closing = str(chosen.get("closing") or "Warmly,")
            draft.updated_at = now
            _handle_db_commit(session)
            return {"ok": True, "draft": _serialize_draft(draft), "variant": chosen}

        # No existing draft specified: create a new editable card_draft for the target.
        if payload.person_id or payload.household_id:
            person_id = payload.person_id
            household_id = payload.household_id
        else:
            person_id = req_data.get("person_id")
            household_id = req_data.get("household_id")
        _validate_xor_target(person_id, household_id)

        if person_id:
            if session.scalars(select(Person).where(Person.id == person_id)).first() is None:
                raise HTTPException(status_code=404, detail="Person not found.")
        if household_id:
            if session.scalars(select(Household).where(Household.id == household_id)).first() is None:
                raise HTTPException(status_code=404, detail="Household not found.")

        signer_group_id = payload.signer_group_id or req_data.get("signer_group_id")
        if signer_group_id:
            if session.scalars(select(SignerGroup).where(SignerGroup.id == signer_group_id)).first() is None:
                raise HTTPException(status_code=404, detail="Signer group not found.")

        to_addrs = _default_to_addrs_for_target(
            session,
            person_id=person_id,
            household_id=household_id,
        )
        draft = CardDraft(
            workspace_id=ctx.workspace_id,
            slug=f"gen-{new_id()[:8]}",
            campaign_item_id=None,
            person_id=person_id,
            household_id=household_id,
            signer_group_id=signer_group_id,
            occasion_type=str(req_data.get("occasion_type") or "personal"),
            template=payload.template or "holiday-classic",
            to_addrs_json=json.dumps(to_addrs, ensure_ascii=False),
            subject=str(chosen.get("subject") or ""),
            title="Warm Regards",
            subtitle="",
            salutation=str(chosen.get("salutation") or ""),
            paragraphs_json=json.dumps(
                [str(p) for p in (chosen.get("paragraphs") or [])],
                ensure_ascii=False,
            ),
            closing=str(chosen.get("closing") or "Warmly,"),
            include_signature_image=True,
            footer_style="personal",
            created_at=now,
            updated_at=now,
        )
        session.add(draft)
        session.flush()
        job.card_draft_id = draft.id
        job.updated_at = now
        _handle_db_commit(session)
        return {"ok": True, "draft": _serialize_draft(draft), "variant": chosen}

    # -----------------------------------------------------------------------
    # Card-to-PNG rendering, Share Assist, and official LinkedIn OAuth/Publish
    # -----------------------------------------------------------------------

    def _require_social_credential_owner(ctx: AuthContext) -> None:
        hook = getattr(app.state, "social_credential_auth_hook", None)
        if hook is not None:
            hook(ctx)
            return
        if ctx.role != "owner" and not ctx.is_instance_admin:
            raise HTTPException(
                status_code=403,
                detail="Workspace owner role is required to connect or disconnect LinkedIn credentials.",
            )

    def _get_linkedin_publisher() -> social_mod.SocialPublisherAdapter:
        adapter = resolved_social_registry.get(social_mod.LINKEDIN_PROVIDER_ID)
        if adapter is None:
            raise HTTPException(status_code=503, detail="LinkedIn publisher adapter is unavailable.")
        return adapter

    def _get_linkedin_config() -> social_mod.LinkedInOAuthConfig:
        adapter = resolved_social_registry.get(social_mod.LINKEDIN_PROVIDER_ID)
        cfg = getattr(adapter, "config", None)
        if isinstance(cfg, social_mod.LinkedInOAuthConfig):
            return cfg
        return resolved_linkedin_config

    @app.post("/api/card-drafts/{draft_id}/render-png", status_code=201)
    def api_enqueue_card_png_render(
        draft_id: str,
        payload: RenderPngRequest,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        draft = session.scalars(select(CardDraft).where(CardDraft.id == draft_id)).first()
        if draft is None:
            raise HTTPException(status_code=404, detail="Card draft not found.")
        try:
            size_label, _, _ = png_renderer_mod.parse_png_size(payload.size)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        now = utc_now()
        timeout_sec = max(1, int(round(float(payload.timeout_seconds))))
        job_payload = {
            "card_draft_id": draft.id,
            "size": size_label,
            "omit_private_footer": bool(payload.omit_private_footer),
            "timeout_seconds": float(payload.timeout_seconds),
        }
        job = BackgroundJob(
            workspace_id=ctx.workspace_id,
            job_type=CARD_PNG_RENDER_JOB_TYPE,
            card_draft_id=draft.id,
            status="queued",
            payload_json=json.dumps(job_payload, ensure_ascii=False),
            result_json="{}",
            error="",
            timeout_seconds=timeout_sec,
            created_at=now,
            updated_at=now,
        )
        session.add(job)
        _handle_db_commit(session)
        return {"job": _serialize_background_job(job)}

    @app.get("/api/png-renders/{media_asset_id}")
    def api_download_png_render(
        media_asset_id: str,
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> Response:
        asset = session.scalars(
            select(MediaAsset).where(
                MediaAsset.id == media_asset_id,
                MediaAsset.asset_kind == png_renderer_mod.PNG_RENDER_ASSET_KIND,
            )
        ).first()
        if asset is None:
            raise HTTPException(status_code=404, detail="Rendered PNG asset not found.")
        try:
            png_bytes = resolved_media_store.get_blob(session.workspace_id, asset.blob_key)
        except BlobNotFoundError:
            raise HTTPException(status_code=404, detail="Rendered PNG blob not found.") from None

        raw_name = Path(asset.original_filename or "").name
        cleaned_stem = png_renderer_mod._SAFE_FILENAME_RE.sub("-", Path(raw_name).stem).strip(".-_")
        if cleaned_stem:
            safe_name = f"{cleaned_stem[:96]}.png"
        else:
            safe_name = png_renderer_mod.sanitize_png_filename(
                asset.id[:12],
                f"{asset.width or 1200}x{asset.height or 630}",
            )
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'",
                "Cache-Control": "no-store",
                "Content-Disposition": f'attachment; filename="{safe_name}"',
            },
        )

    @app.get("/api/card-drafts/{draft_id}/share-assist")
    def api_get_share_assist(
        draft_id: str,
        omit_private_footer: bool = Query(default=True),
        media_asset_id: str | None = Query(default=None),
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        draft = session.scalars(select(CardDraft).where(CardDraft.id == draft_id)).first()
        if draft is None:
            raise HTTPException(status_code=404, detail="Card draft not found.")

        png_asset: MediaAsset | None = None
        if media_asset_id:
            png_asset = session.scalars(
                select(MediaAsset).where(
                    MediaAsset.id == media_asset_id,
                    MediaAsset.asset_kind == png_renderer_mod.PNG_RENDER_ASSET_KIND,
                )
            ).first()
            if png_asset is None:
                raise HTTPException(status_code=404, detail="Rendered PNG asset not found.")
        else:
            last_job = session.scalars(
                select(BackgroundJob)
                .where(
                    BackgroundJob.card_draft_id == draft.id,
                    BackgroundJob.job_type == CARD_PNG_RENDER_JOB_TYPE,
                    BackgroundJob.status == "succeeded",
                )
                .order_by(BackgroundJob.finished_at.desc(), BackgroundJob.created_at.desc())
                .limit(1)
            ).first()
            if last_job is not None:
                res = _parse_json_obj(last_job.result_json)
                last_asset_id = str(res.get("media_asset_id") or "").strip()
                if last_asset_id:
                    png_asset = session.scalars(
                        select(MediaAsset).where(
                            MediaAsset.id == last_asset_id,
                            MediaAsset.asset_kind == png_renderer_mod.PNG_RENDER_ASSET_KIND,
                        )
                    ).first()

        ws = session.scalars(select(Workspace).where(Workspace.id == ctx.workspace_id)).first()
        profile = _workspace_profile_dict(ws, cfg_mod.load_profile(paths))
        signer_group_data = (
            card_renderer.load_signer_group_render_data(
                session,
                draft.signer_group_id,
                resolved_media_store,
            )
            if draft.signer_group_id
            else None
        )
        return social_mod.build_share_assist_payload(
            session,
            draft,
            profile=profile,
            signer_group_data=signer_group_data,
            omit_private_footer=omit_private_footer,
            png_asset=png_asset,
        )

    @app.post("/api/share-assist/log", status_code=201)
    def api_log_share_assist(
        payload: ShareAssistLogRequest,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        platform = payload.platform.strip().lower()
        if platform not in social_mod.VALID_SHARE_ASSIST_PLATFORMS:
            allowed = ", ".join(social_mod.VALID_SHARE_ASSIST_PLATFORMS)
            raise HTTPException(
                status_code=422,
                detail=f"Unsupported Share Assist platform {payload.platform!r}; expected one of: {allowed}.",
            )

        draft: CardDraft | None = None
        if payload.card_draft_id:
            draft = session.scalars(
                select(CardDraft).where(CardDraft.id == payload.card_draft_id)
            ).first()
            if draft is None:
                raise HTTPException(status_code=404, detail="Card draft not found.")

        if payload.media_asset_id:
            asset = session.scalars(
                select(MediaAsset).where(MediaAsset.id == payload.media_asset_id)
            ).first()
            if asset is None:
                raise HTTPException(status_code=404, detail="Media asset not found.")
            if (
                asset.asset_kind != png_renderer_mod.PNG_RENDER_ASSET_KIND
                and (asset.content_type or "").lower() != "image/png"
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Share Assist media_asset_id must reference a rendered PNG asset.",
                )

        recipient_ids: list[str] = []
        if payload.recipient_person_ids:
            cleaned = list(
                dict.fromkeys(str(pid).strip() for pid in payload.recipient_person_ids if str(pid).strip())
            )
            found = list(session.scalars(select(Person).where(Person.id.in_(cleaned))).all())
            if len(found) != len(cleaned):
                raise HTTPException(
                    status_code=404,
                    detail="One or more recipient_person_ids were not found in this workspace.",
                )
            recipient_ids = cleaned
        elif draft is not None:
            recipient_ids = resolve_target_person_ids(
                session,
                person_id=draft.person_id,
                household_id=draft.household_id,
            )

        if not recipient_ids:
            raise HTTPException(
                status_code=422,
                detail="At least one workspace recipient person is required to log a Share Assist share.",
            )

        now = _as_utc(payload.occurred_at) or utc_now()
        post = SocialPost(
            workspace_id=ctx.workspace_id,
            card_draft_id=draft.id if draft is not None else None,
            media_asset_id=payload.media_asset_id,
            platform=platform,
            visibility="manual",
            caption=payload.caption,
            status="share_assisted",
            external_post_id="",
            external_url="",
            error="",
            published_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(post)
        session.flush()

        interaction = social_mod.record_social_interaction(
            session,
            platform=platform,
            caption=payload.caption,
            social_post_id=post.id,
            card_draft=draft,
            recipient_person_ids=recipient_ids,
            summary=payload.summary,
            occurred_at=now,
        )
        _handle_db_commit(session)

        serialized_interaction: dict[str, Any] | None = None
        if interaction is not None:
            parts = list(
                session.scalars(
                    select(InteractionParticipant).where(
                        InteractionParticipant.interaction_id == interaction.id
                    )
                ).all()
            )
            p_ids = [pt.person_id for pt in parts]
            people_map = {
                p.id: p for p in session.scalars(select(Person).where(Person.id.in_(p_ids))).all()
            }
            serialized_interaction = _serialize_interaction(
                interaction,
                [(pt, people_map.get(pt.person_id)) for pt in parts],
            )

        return {
            "ok": True,
            "social_post": _serialize_social_post(post),
            "interaction": serialized_interaction,
        }

    @app.get("/api/social/linkedin/status")
    def api_linkedin_status(
        card_draft_id: str | None = Query(default=None),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        status_payload = social_mod.get_linkedin_connection_status(
            session,
            config=_get_linkedin_config(),
        )
        stmt = select(SocialPost).where(SocialPost.platform == social_mod.LINKEDIN_PROVIDER_ID)
        if card_draft_id:
            stmt = stmt.where(SocialPost.card_draft_id == card_draft_id)
        posts = list(
            session.scalars(
                stmt.order_by(SocialPost.created_at.desc(), SocialPost.id.desc()).limit(20)
            ).all()
        )
        return {
            "connection": status_payload,
            "posts": [_serialize_social_post(p) for p in posts],
        }

    @app.post("/api/social/linkedin/connect")
    def api_linkedin_connect(
        payload: LinkedInConnectRequest | None = None,
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        _require_social_credential_owner(ctx)
        adapter = _get_linkedin_publisher()
        cfg = _get_linkedin_config()
        try:
            valid_redirect = social_mod.validate_configured_redirect_uri(
                payload.redirect_uri if payload is not None else None,
                expected_redirect_uri=cfg.redirect_uri,
            )
            pending = resolved_oauth_state_store.issue(
                workspace_id=ctx.workspace_id,
                user_id=ctx.user_id,
                provider_id=social_mod.LINKEDIN_PROVIDER_ID,
                redirect_uri=valid_redirect,
            )
            authorize_url = adapter.build_authorize_url(
                state=pending.state,
                code_challenge=pending.code_challenge,
                redirect_uri=valid_redirect,
                scope=payload.scope if payload is not None else None,
            )
        except social_mod.SocialError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None

        return {
            "provider": social_mod.LINKEDIN_PROVIDER_ID,
            "authorize_url": authorize_url,
            "state": pending.state,
            "code_challenge_method": "S256",
            "expires_in_seconds": resolved_oauth_state_store.ttl_seconds,
        }

    async def _complete_linkedin_callback(
        *,
        code: str,
        state: str,
        redirect_uri: str | None,
        ctx: AuthContext,
    ) -> dict[str, Any]:
        _require_social_credential_owner(ctx)
        adapter = _get_linkedin_publisher()
        cfg = _get_linkedin_config()
        try:
            valid_redirect = social_mod.validate_configured_redirect_uri(
                redirect_uri,
                expected_redirect_uri=cfg.redirect_uri,
            )
            pending = resolved_oauth_state_store.consume(
                state=state,
                workspace_id=ctx.workspace_id,
                user_id=ctx.user_id,
                provider_id=social_mod.LINKEDIN_PROVIDER_ID,
                redirect_uri=valid_redirect,
            )
            token_bundle = await adapter.exchange_code(
                code=code,
                code_verifier=pending.code_verifier,
                redirect_uri=pending.redirect_uri,
            )
        except social_mod.SocialError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None

        kr = _resolve_key_ring()
        with open_workspace_session(resolved_engine, ctx.workspace_id) as session:
            social_mod.store_linkedin_tokens(session, token_bundle, key_ring=kr)
            _handle_db_commit(session)
            connection = social_mod.get_linkedin_connection_status(session, config=cfg)

        return {"ok": True, "connection": connection}

    @app.get("/api/social/linkedin/callback")
    async def api_linkedin_callback_get(
        code: str = Query(default=""),
        state: str = Query(default=""),
        error: str = Query(default=""),
        error_description: str = Query(default=""),
        redirect_uri: str | None = Query(default=None),
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        if error:
            safe_err = social_mod.redact_social_error(f"{error}: {error_description}")
            raise HTTPException(status_code=400, detail=f"LinkedIn OAuth refused: {safe_err}")
        if not code.strip():
            raise HTTPException(status_code=400, detail="Missing OAuth authorization code.")
        return await _complete_linkedin_callback(
            code=code,
            state=state,
            redirect_uri=redirect_uri,
            ctx=ctx,
        )

    @app.post("/api/social/linkedin/callback")
    async def api_linkedin_callback_post(
        payload: LinkedInCallbackRequest,
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        return await _complete_linkedin_callback(
            code=payload.code,
            state=payload.state,
            redirect_uri=payload.redirect_uri,
            ctx=ctx,
        )

    @app.delete("/api/social/linkedin/disconnect")
    @app.post("/api/social/linkedin/disconnect")
    async def api_linkedin_disconnect(
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        _require_social_credential_owner(ctx)
        adapter = _get_linkedin_publisher()
        await adapter.disconnect(token=None)
        with open_workspace_session(resolved_engine, ctx.workspace_id) as session:
            removed = social_mod.disconnect_linkedin_credential(session)
            _handle_db_commit(session)
            connection = social_mod.get_linkedin_connection_status(
                session,
                config=_get_linkedin_config(),
            )
        return {"ok": True, "disconnected": removed, "connection": connection}

    @app.post("/api/social/linkedin/publish", status_code=201)
    def api_linkedin_publish(
        payload: LinkedInPublishRequest,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        if not payload.confirm_publish:
            raise HTTPException(
                status_code=422,
                detail="Explicit human confirmation (confirm_publish=true) is required before publishing to LinkedIn.",
            )
        try:
            clean_visibility, _ = social_mod.normalize_linkedin_visibility(payload.visibility)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        conn_status = social_mod.get_linkedin_connection_status(
            session,
            config=_get_linkedin_config(),
        )
        if not conn_status["connected"]:
            raise HTTPException(
                status_code=422,
                detail="LinkedIn account is not connected for this workspace.",
            )

        clean_caption = payload.caption.strip()
        if not clean_caption:
            raise HTTPException(
                status_code=422,
                detail="LinkedIn post caption must not be empty.",
            )

        draft = session.scalars(
            select(CardDraft).where(CardDraft.id == payload.card_draft_id)
        ).first()
        if draft is None:
            raise HTTPException(status_code=404, detail="Card draft not found.")

        if payload.media_asset_id:
            asset = session.scalars(
                select(MediaAsset).where(MediaAsset.id == payload.media_asset_id)
            ).first()
            if asset is None:
                raise HTTPException(status_code=404, detail="Media asset not found.")
            if (
                asset.asset_kind != png_renderer_mod.PNG_RENDER_ASSET_KIND
                or (asset.content_type or "").lower() != "image/png"
            ):
                raise HTTPException(
                    status_code=422,
                    detail="LinkedIn publish media_asset_id must reference a rendered PNG asset.",
                )

        recipient_ids: list[str] = []
        if payload.recipient_person_ids:
            cleaned = list(
                dict.fromkeys(str(pid).strip() for pid in payload.recipient_person_ids if str(pid).strip())
            )
            found = list(session.scalars(select(Person).where(Person.id.in_(cleaned))).all())
            if len(found) != len(cleaned):
                raise HTTPException(
                    status_code=404,
                    detail="One or more recipient_person_ids were not found in this workspace.",
                )
            recipient_ids = cleaned

        now = utc_now()
        post = SocialPost(
            workspace_id=ctx.workspace_id,
            card_draft_id=draft.id,
            media_asset_id=payload.media_asset_id,
            platform=social_mod.LINKEDIN_PROVIDER_ID,
            visibility=clean_visibility,
            caption=payload.caption.strip(),
            status="queued",
            external_post_id="",
            external_url="",
            error="",
            published_at=None,
            created_at=now,
            updated_at=now,
        )
        session.add(post)
        session.flush()

        job_payload = {
            "social_post_id": post.id,
            "provider_id": social_mod.LINKEDIN_PROVIDER_ID,
            "card_draft_id": draft.id,
            "media_asset_id": payload.media_asset_id,
            "recipient_person_ids": recipient_ids,
        }
        job = BackgroundJob(
            workspace_id=ctx.workspace_id,
            job_type=LINKEDIN_PUBLISH_JOB_TYPE,
            card_draft_id=draft.id,
            status="queued",
            payload_json=json.dumps(job_payload, ensure_ascii=False),
            result_json="{}",
            error="",
            timeout_seconds=int(payload.timeout_seconds),
            created_at=now,
            updated_at=now,
        )
        session.add(job)
        _handle_db_commit(session)
        return {
            "job": _serialize_background_job(job),
            "social_post": _serialize_social_post(post),
        }

    @app.get("/api/social/posts")
    def api_list_social_posts(
        card_draft_id: str | None = Query(default=None),
        platform: str | None = Query(default=None),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        stmt = select(SocialPost)
        if card_draft_id:
            stmt = stmt.where(SocialPost.card_draft_id == card_draft_id)
        if platform:
            stmt = stmt.where(SocialPost.platform == platform.strip().lower())
        rows = list(
            session.scalars(
                stmt.order_by(SocialPost.created_at.desc(), SocialPost.id.desc()).limit(50)
            ).all()
        )
        return {"posts": [_serialize_social_post(p) for p in rows]}

    # -----------------------------------------------------------------------
    # Hosted workspace members, SMTP credentials, Gmail OAuth, and instance admin
    # -----------------------------------------------------------------------

    @app.get("/api/workspace/members")
    def api_list_workspace_members(
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to view workspace members.")
        rows = list(
            session.scalars(
                select(UserMembership).order_by(
                    UserMembership.created_at.asc(),
                    UserMembership.id.asc(),
                )
            ).all()
        )
        return {
            "members": [
                {
                    "id": m.id,
                    "workspace_id": m.workspace_id,
                    "user_id": m.user_id,
                    "email": m.email,
                    "display_name": m.display_name,
                    "role": m.role,
                    "is_instance_admin": bool(m.is_instance_admin),
                    "status": m.status,
                    "created_at": _iso_dt(m.created_at),
                    "updated_at": _iso_dt(m.updated_at),
                }
                for m in rows
            ]
        }

    @app.patch("/api/workspace/members/{member_id}")
    def api_update_workspace_member(
        member_id: str,
        payload: WorkspaceMemberUpdateRequest,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to manage workspace members.")
        member = session.scalars(select(UserMembership).where(UserMembership.id == member_id)).first()
        if member is None:
            raise HTTPException(status_code=404, detail="Workspace member not found.")
        updates = payload.model_dump(exclude_unset=True)
        if "role" in updates and updates["role"] is not None:
            clean_role = str(updates["role"]).strip().lower()
            if clean_role not in ("owner", "member"):
                raise HTTPException(status_code=422, detail="Member role must be 'owner' or 'member'.")
            member.role = clean_role
        if "status" in updates and updates["status"] is not None:
            clean_status = str(updates["status"]).strip().lower()
            if clean_status not in ("active", "disabled"):
                raise HTTPException(status_code=422, detail="Member status must be 'active' or 'disabled'.")
            member.status = clean_status
        member.updated_at = utc_now()
        _handle_db_commit(session)
        return {
            "member": {
                "id": member.id,
                "workspace_id": member.workspace_id,
                "user_id": member.user_id,
                "email": member.email,
                "role": member.role,
                "status": member.status,
            }
        }

    @app.delete("/api/workspace/members/{member_id}")
    def api_delete_workspace_member(
        member_id: str,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to remove workspace members.")
        member = session.scalars(select(UserMembership).where(UserMembership.id == member_id)).first()
        if member is None:
            raise HTTPException(status_code=404, detail="Workspace member not found.")
        if member.user_id == ctx.user_id:
            raise HTTPException(status_code=422, detail="Owners cannot delete their own membership.")
        session.delete(member)
        _handle_db_commit(session)
        return {"deleted": True, "id": member_id}

    @app.get("/api/credentials/smtp")
    def api_get_smtp_credential_status(
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        row = session.scalars(
            select(WorkspaceCredential)
            .where(WorkspaceCredential.purpose == DEFAULT_SMTP_PURPOSE)
            .order_by(WorkspaceCredential.updated_at.desc(), WorkspaceCredential.id.desc())
        ).first()
        if row is None:
            return {"configured": False}
        meta = _parse_json_obj(row.metadata_json)
        return {
            "configured": True,
            "credential_id": row.id,
            "label": row.label,
            "host": str(meta.get("host") or ""),
            "port": meta.get("port"),
            "tls_mode": str(meta.get("tls_mode") or "starttls"),
            "username_masked": str(meta.get("username_masked") or ""),
            "updated_at": _iso_dt(row.updated_at),
        }

    @app.put("/api/credentials/smtp")
    def api_put_smtp_credential(
        payload: SMTPCredentialUpdateRequest,
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to update SMTP credentials.")
        clean_tls = payload.tls_mode.strip().lower()
        if clean_tls not in ("starttls", "tls", "smtps", "ssl", "implicit_tls", "implicit-tls"):
            raise HTTPException(
                status_code=422,
                detail="Plaintext SMTP is prohibited; tls_mode must be 'starttls' or 'smtps'.",
            )
        norm_tls = "smtps" if clean_tls in ("smtps", "ssl", "implicit_tls", "implicit-tls") else "starttls"
        if is_hosted_mode:
            validator = build_hosted_smtp_host_validator(resolver=net_guard_resolver)
            try:
                validator(payload.host.strip(), int(payload.port))
            except MailConfigurationError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None

        kr = _resolve_key_ring()
        now = utc_now()
        existing = session.scalars(
            select(WorkspaceCredential)
            .where(WorkspaceCredential.purpose == DEFAULT_SMTP_PURPOSE)
            .order_by(WorkspaceCredential.updated_at.desc(), WorkspaceCredential.id.desc())
        ).first()
        cred_id = existing.id if existing is not None else new_id()
        key_ver, env_json = crypto_mod.encrypt_json(
            {
                "host": payload.host.strip(),
                "port": int(payload.port),
                "username": payload.username.strip(),
                "password": payload.password,
                "tls_mode": norm_tls,
            },
            workspace_id=ctx.workspace_id,
            credential_id=cred_id,
            purpose=DEFAULT_SMTP_PURPOSE,
            key_ring=kr,
        )
        raw_user = payload.username.strip()
        masked_user = (
            f"{raw_user[:2]}***@{raw_user.split('@', 1)[1]}"
            if "@" in raw_user
            else (f"{raw_user[:2]}***" if len(raw_user) > 2 else "***")
        )
        meta = {
            "host": payload.host.strip(),
            "port": int(payload.port),
            "tls_mode": norm_tls,
            "username_masked": masked_user,
        }
        if existing is not None:
            existing.key_version = key_ver
            existing.ciphertext = env_json
            existing.label = payload.label.strip() or "Workspace SMTP"
            existing.metadata_json = json.dumps(meta, ensure_ascii=False)
            existing.updated_at = now
        else:
            session.add(
                WorkspaceCredential(
                    id=cred_id,
                    workspace_id=ctx.workspace_id,
                    purpose=DEFAULT_SMTP_PURPOSE,
                    label=payload.label.strip() or "Workspace SMTP",
                    key_version=key_ver,
                    ciphertext=env_json,
                    metadata_json=json.dumps(meta, ensure_ascii=False),
                    created_at=now,
                    updated_at=now,
                )
            )
        _handle_db_commit(session)
        return {
            "ok": True,
            "configured": True,
            "credential_id": cred_id,
            "host": meta["host"],
            "port": meta["port"],
            "tls_mode": meta["tls_mode"],
            "username_masked": masked_user,
        }

    @app.delete("/api/credentials/smtp")
    def api_delete_smtp_credential(
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to delete SMTP credentials.")
        rows = list(
            session.scalars(
                select(WorkspaceCredential).where(WorkspaceCredential.purpose == DEFAULT_SMTP_PURPOSE)
            ).all()
        )
        for row in rows:
            session.delete(row)
        _handle_db_commit(session)
        return {"ok": True, "deleted": len(rows) > 0}

    # Gmail OAuth (gmail.send) connect / callback / disconnect / masked status

    @app.get("/api/mail/gmail/status")
    def api_gmail_status(
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        return {
            "connection": get_gmail_connection_status(
                session,
                config=resolved_gmail_config,
            )
        }

    @app.post("/api/mail/gmail/connect")
    def api_gmail_connect(
        payload: GmailConnectRequest | None = None,
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to connect Gmail OAuth.")
        try:
            valid_redirect = social_mod.validate_configured_redirect_uri(
                payload.redirect_uri if payload is not None else None,
                expected_redirect_uri=resolved_gmail_config.redirect_uri,
            )
            pending = resolved_oauth_state_store.issue(
                workspace_id=ctx.workspace_id,
                user_id=ctx.user_id,
                provider_id=GMAIL_OAUTH_CREDENTIAL_PURPOSE,
                redirect_uri=valid_redirect,
            )
            authorize_url = build_gmail_authorize_url(
                resolved_gmail_config,
                state=pending.state,
                code_challenge=pending.code_challenge,
                redirect_uri=valid_redirect,
                scope=payload.scope if payload is not None else None,
            )
        except social_mod.SocialError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
        except MailConfigurationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        return {
            "provider": "gmail",
            "authorize_url": authorize_url,
            "state": pending.state,
            "code_challenge_method": "S256",
            "expires_in_seconds": resolved_oauth_state_store.ttl_seconds,
        }

    async def _complete_gmail_callback(
        *,
        code: str,
        state: str,
        redirect_uri: str | None,
        ctx: AuthContext,
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to connect Gmail OAuth.")
        try:
            valid_redirect = social_mod.validate_configured_redirect_uri(
                redirect_uri,
                expected_redirect_uri=resolved_gmail_config.redirect_uri,
            )
            pending = resolved_oauth_state_store.consume(
                state=state,
                workspace_id=ctx.workspace_id,
                user_id=ctx.user_id,
                provider_id=GMAIL_OAUTH_CREDENTIAL_PURPOSE,
                redirect_uri=valid_redirect,
            )
            bundle = await exchange_gmail_code(
                resolved_gmail_config,
                code=code,
                code_verifier=pending.code_verifier,
                redirect_uri=pending.redirect_uri,
                transport=gmail_oauth_http_transport,
            )
        except social_mod.SocialError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
        except MailTransportError as exc:
            raise HTTPException(status_code=502, detail=redact_job_error(str(exc))) from None

        kr = _resolve_key_ring()
        with open_workspace_session(resolved_engine, ctx.workspace_id) as session:
            store_gmail_tokens(session, bundle, key_ring=kr)
            _handle_db_commit(session)
            connection = get_gmail_connection_status(session, config=resolved_gmail_config)
        return {"ok": True, "connection": connection}

    @app.get("/api/mail/gmail/callback")
    async def api_gmail_callback_get(
        code: str = Query(default=""),
        state: str = Query(default=""),
        error: str = Query(default=""),
        error_description: str = Query(default=""),
        redirect_uri: str | None = Query(default=None),
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        if error:
            safe_err = redact_job_error(f"{error}: {error_description}")
            raise HTTPException(status_code=400, detail=f"Gmail OAuth refused: {safe_err}")
        if not code.strip():
            raise HTTPException(status_code=400, detail="Missing Gmail OAuth authorization code.")
        return await _complete_gmail_callback(
            code=code,
            state=state,
            redirect_uri=redirect_uri,
            ctx=ctx,
        )

    @app.post("/api/mail/gmail/callback")
    async def api_gmail_callback_post(
        payload: GmailCallbackRequest,
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        return await _complete_gmail_callback(
            code=payload.code,
            state=payload.state,
            redirect_uri=payload.redirect_uri,
            ctx=ctx,
        )

    @app.delete("/api/mail/gmail/disconnect")
    @app.post("/api/mail/gmail/disconnect")
    def api_gmail_disconnect(
        ctx: AuthContext = Depends(get_auth_context),
        session: WorkspaceScopedSession = Depends(get_workspace_session),
    ) -> dict[str, Any]:
        require_workspace_owner(ctx, detail="Workspace owner role is required to disconnect Gmail OAuth.")
        removed = disconnect_gmail_credential(session)
        _handle_db_commit(session)
        return {
            "ok": True,
            "disconnected": removed,
            "connection": get_gmail_connection_status(session, config=resolved_gmail_config),
        }

    # Instance admin routes (/api/admin/invites, /api/admin/quotas)

    def _serialize_invite(inv: Invite) -> dict[str, Any]:
        return {
            "id": inv.id,
            "code_hash_prefix": inv.code_hash[:12],
            "email": inv.email,
            "workspace_id": inv.workspace_id,
            "role": inv.role,
            "max_uses": int(inv.max_uses),
            "uses_count": int(inv.uses_count),
            "expires_at": _iso_dt(inv.expires_at),
            "revoked_at": _iso_dt(inv.revoked_at),
            "created_by_user_id": inv.created_by_user_id,
            "note": inv.note,
            "created_at": _iso_dt(inv.created_at),
            "updated_at": _iso_dt(inv.updated_at),
        }

    @app.get("/api/admin/invites")
    def api_admin_list_invites(
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        require_instance_admin(ctx)
        with open_system_session(resolved_engine, reason="admin list invites") as sys_session:
            rows = list(
                sys_session.scalars(
                    select(Invite).order_by(Invite.created_at.desc(), Invite.id.desc())
                ).all()
            )
            return {"invites": [_serialize_invite(r) for r in rows]}

    @app.post("/api/admin/invites", status_code=201)
    def api_admin_create_invite(
        payload: InviteCreateRequest,
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        require_instance_admin(ctx)
        expires_at = (
            utc_now() + timedelta(hours=int(payload.expires_in_hours))
            if payload.expires_in_hours is not None
            else None
        )
        try:
            inv, plaintext_code = create_invite(
                resolved_engine,
                created_by_user_id=ctx.user_id,
                email=payload.email,
                workspace_id=payload.workspace_id,
                role=payload.role,
                max_uses=payload.max_uses,
                expires_at=expires_at,
                note=payload.note,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return {
            "invite": _serialize_invite(inv),
            "invite_code": plaintext_code,
        }

    @app.post("/api/admin/invites/{invite_id}/revoke")
    def api_admin_revoke_invite(
        invite_id: str,
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        require_instance_admin(ctx)
        with open_system_session(resolved_engine, reason="admin revoke invite") as sys_session:
            inv = sys_session.scalars(select(Invite).where(Invite.id == invite_id)).first()
            if inv is None:
                raise HTTPException(status_code=404, detail="Invite not found.")
            now = utc_now()
            inv.revoked_at = now
            inv.updated_at = now
            sys_session.commit()
            return {"ok": True, "invite": _serialize_invite(inv)}

    @app.get("/api/admin/quotas")
    def api_admin_list_quotas(
        workspace_id: str | None = Query(default=None),
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        require_instance_admin(ctx)
        rows: list[WorkspaceRateLimit] = []
        if workspace_id:
            with open_workspace_session(resolved_engine, workspace_id) as ws_session:
                rows = list(
                    ws_session.scalars(
                        select(WorkspaceRateLimit).order_by(WorkspaceRateLimit.category.asc())
                    ).all()
                )
        else:
            # Query workspace IDs from the root workspaces table, then read each
            # workspace's quotas inside WorkspaceScopedSession so PostgreSQL
            # FORCE ROW LEVEL SECURITY under NOBYPASSRLS returns every workspace's rows.
            with open_system_session(resolved_engine, reason="admin list workspace ids for quotas") as sys_session:
                ws_ids = list(
                    sys_session.scalars(
                        select(Workspace.id).order_by(Workspace.id.asc())
                    ).all()
                )
            for ws_id in ws_ids:
                with open_workspace_session(resolved_engine, ws_id) as ws_session:
                    rows.extend(
                        ws_session.scalars(
                            select(WorkspaceRateLimit).order_by(WorkspaceRateLimit.category.asc())
                        ).all()
                    )
        return {
            "quotas": [
                {
                    "id": r.id,
                    "workspace_id": r.workspace_id,
                    "category": r.category,
                    "max_requests": int(r.max_requests),
                    "window_seconds": int(r.window_seconds),
                    "updated_at": _iso_dt(r.updated_at),
                }
                for r in rows
            ],
            "hosted_defaults": {
                RATE_LIMIT_CATEGORY_LLM: {
                    "max_requests": default_llm_max,
                    "window_seconds": default_llm_win,
                },
                RATE_LIMIT_CATEGORY_MAIL: {
                    "max_requests": default_mail_max,
                    "window_seconds": default_mail_win,
                },
            },
        }

    @app.put("/api/admin/quotas/{workspace_id}")
    def api_admin_set_workspace_quota(
        workspace_id: str,
        payload: WorkspaceQuotaUpdateRequest,
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        require_instance_admin(ctx)
        clean_cat = payload.category.strip()
        if clean_cat not in VALID_RATE_LIMIT_CATEGORIES:
            raise HTTPException(
                status_code=422,
                detail=f"Unsupported quota category {payload.category!r}; expected one of {VALID_RATE_LIMIT_CATEGORIES}.",
            )
        with open_system_session(resolved_engine, reason="admin verify workspace exists") as sys_session:
            ws = sys_session.scalars(select(Workspace).where(Workspace.id == workspace_id)).first()
            if ws is None:
                raise HTTPException(status_code=404, detail="Target workspace not found.")

        now = utc_now()
        with open_workspace_session(resolved_engine, workspace_id) as ws_session:
            existing = ws_session.scalars(
                select(WorkspaceRateLimit).where(WorkspaceRateLimit.category == clean_cat)
            ).first()
            if existing is not None:
                existing.max_requests = int(payload.max_requests)
                existing.window_seconds = int(payload.window_seconds)
                existing.updated_at = now
                row = existing
            else:
                row = WorkspaceRateLimit(
                    id=new_id(),
                    workspace_id=workspace_id,
                    category=clean_cat,
                    max_requests=int(payload.max_requests),
                    window_seconds=int(payload.window_seconds),
                    created_at=now,
                    updated_at=now,
                )
                ws_session.add(row)
            _handle_db_commit(ws_session)
            return {
                "ok": True,
                "quota": {
                    "id": row.id,
                    "workspace_id": row.workspace_id,
                    "category": row.category,
                    "max_requests": int(row.max_requests),
                    "window_seconds": int(row.window_seconds),
                    "updated_at": _iso_dt(row.updated_at),
                },
            }

    # -----------------------------------------------------------------------
    # Jobs inspection and DB-polled SSE (short-lived session per tick)
    # -----------------------------------------------------------------------

    @app.get("/api/jobs/{job_id}")
    def api_get_job(
        job_id: str,
        ctx: AuthContext = Depends(get_auth_context),
    ) -> dict[str, Any]:
        snapshot = _read_job_snapshot(resolved_engine, ctx.workspace_id, job_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        return {"job": snapshot}

    @app.get("/api/jobs/{job_id}/events")
    async def api_job_events_sse(
        job_id: str,
        request: Request,
        ctx: AuthContext = Depends(get_auth_context),
    ) -> StreamingResponse:
        # Short-lived scoped session check before opening the stream (releases DB connection immediately).
        initial = await asyncio.to_thread(_read_job_snapshot, resolved_engine, ctx.workspace_id, job_id)
        if initial is None:
            raise HTTPException(status_code=404, detail="Job not found.")

        async def _event_stream() -> AsyncIterator[str]:
            last_signature: tuple[Any, ...] | None = None
            snapshot: dict[str, Any] | None = initial
            while True:
                if snapshot is None:
                    break
                sig = (
                    snapshot.get("status"),
                    snapshot.get("updated_at"),
                    snapshot.get("error"),
                    snapshot.get("terminal"),
                )
                if sig != last_signature:
                    last_signature = sig
                    payload_str = json.dumps(snapshot, ensure_ascii=False)
                    yield f"event: status\ndata: {payload_str}\n\n"
                if snapshot.get("terminal"):
                    break
                if await request.is_disconnected():
                    break
                # Session is already closed; zero DB connections are held while sleeping.
                await asyncio.sleep(poll_interval)
                if await request.is_disconnected():
                    break
                snapshot = await asyncio.to_thread(
                    _read_job_snapshot,
                    resolved_engine,
                    ctx.workspace_id,
                    job_id,
                )

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    # -----------------------------------------------------------------------
    # Optional static frontend dist mount (never shadows /api/* 404 responses)
    # -----------------------------------------------------------------------

    def serve_static_dist(request: Request) -> Response:
        full_path = str(request.path_params.get("full_path") or "")
        clean = full_path.lstrip("/")
        if clean == "api" or clean.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": "Not Found"})

        index_html = resolved_dist / "index.html"
        if not index_html.is_file():
            return JSONResponse(
                status_code=404,
                content={"detail": "Frontend static bundle not built (perennote/static/dist/index.html missing)."},
            )

        dist_root = resolved_dist.resolve()
        if clean:
            candidate = (dist_root / clean).resolve()
            try:
                candidate.relative_to(dist_root)
            except ValueError:
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            if candidate.is_file():
                return FileResponse(candidate)

        return FileResponse(index_html, headers={"Cache-Control": "no-cache"})

    class _NonApiStaticRoute(Route):
        """Catch-all static route that ignores ``/api`` paths so non-GET ``/api/*`` 404s are never turned into 405."""

        def matches(self, scope: dict[str, Any]) -> tuple[Match, dict[str, Any]]:
            if scope.get("type") == "http":
                path = str(scope.get("path") or "")
                if path == "/api" or path.startswith("/api/"):
                    return Match.NONE, {}
            return super().matches(scope)

    app.router.routes.append(
        _NonApiStaticRoute(
            "/{full_path:path}",
            endpoint=serve_static_dist,
            methods=["GET", "HEAD"],
            include_in_schema=False,
        )
    )

    return app


def create_app_from_env() -> FastAPI:
    """ASGI factory entrypoint for ``uvicorn perennote.api:create_app_from_env --factory``."""
    return create_app()
