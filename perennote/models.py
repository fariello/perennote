"""SQLAlchemy 2.0 ORM models for Perennote v1.0.0.

Defines the ``workspaces`` root table and all 22 tenant-scoped domain tables
carrying non-null ``workspace_id``, ``UNIQUE (workspace_id, id)``, composite
``(workspace_id, id)`` foreign keys with ``RESTRICT`` delete semantics, and
portable ANSI exclusive-OR targeting constraints on ``campaign_items`` and
``card_drafts``.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, declared_attr, mapped_column

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

VALID_WORKSPACE_ROLES: tuple[str, ...] = ("owner", "member")
VALID_DECISIONS: tuple[str, ...] = ("Review", "Draft", "Scheduled", "Sent", "Hold", "Skip")
VALID_OCCASION_TYPES: tuple[str, ...] = (
    "birthday",
    "anniversary",
    "work_anniversary",
    "follow_up",
    "custom",
)
VALID_RECURRENCES: tuple[str, ...] = ("none", "annual")
VALID_ASYNC_JOB_STATUSES: tuple[str, ...] = (
    "queued",
    "running",
    "succeeded",
    "failed",
    "timed_out",
)
VALID_SCHEDULED_JOB_STATUSES: tuple[str, ...] = (
    "scheduled",
    "sending",
    "sent",
    "failed",
    "cancelled",
    "stale_review_required",
)
VALID_RATE_LIMIT_CATEGORIES: tuple[str, ...] = (
    "llm_generation",
    "outbound_mail",
)

XOR_TARGET_CHECK_SQL = (
    "((person_id IS NOT NULL AND household_id IS NULL) "
    "OR (person_id IS NULL AND household_id IS NOT NULL))"
)


def new_id() -> str:
    """Return a fresh opaque string primary-key identifier."""
    return uuid.uuid4().hex


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(tz=timezone.utc)


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware UTC DateTime portable across SQLite and PostgreSQL."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        if isinstance(value, datetime):
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)
        raise TypeError(f"Expected datetime or ISO-8601 string, got {type(value).__name__}")

    def process_result_value(self, value: Any, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, str):
            text = value.strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        if isinstance(value, datetime):
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)
        return value


class Base(DeclarativeBase):
    """Declarative base for all Perennote SQLAlchemy 2.0 models."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class TenantScopedMixin:
    """Mixin for every table isolated by a non-null ``workspace_id``."""

    id: Mapped[str] = mapped_column(String(128), primary_key=True, default=new_id)

    @declared_attr
    def workspace_id(cls) -> Mapped[str]:
        return mapped_column(
            String(128),
            ForeignKey("workspaces.id", ondelete="RESTRICT"),
            nullable=False,
            index=True,
        )


def _composite_fk(
    local_col: str,
    target_table: str,
    *,
    name: str | None = None,
) -> ForeignKeyConstraint:
    """Build a composite ``(workspace_id, local_col)`` FK with ``RESTRICT`` semantics."""
    fk_name = name or f"fk_ws_{local_col}_to_{target_table}"
    return ForeignKeyConstraint(
        ["workspace_id", local_col],
        [f"{target_table}.workspace_id", f"{target_table}.id"],
        ondelete="RESTRICT",
        name=fk_name,
    )


class Workspace(Base):
    """Top-level tenant workspace owning all isolated domain records."""

    __tablename__ = "workspaces"

    id: Mapped[str] = mapped_column(String(128), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    from_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    from_email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    default_bcc_email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    location: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    default_footer_key: Mapped[str] = mapped_column(String(128), nullable=False, default="personal")
    writing_style_md: Mapped[str] = mapped_column(Text, nullable=False, default="")
    settings_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class UserMembership(TenantScopedMixin, Base):
    """Associates a user identity with a workspace role and optional instance-admin flag."""

    __tablename__ = "user_memberships"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_user_memberships_workspace_id_id"),
        UniqueConstraint("workspace_id", "user_id", name="uq_user_memberships_workspace_user"),
        CheckConstraint("role IN ('owner', 'member')", name="user_memberships_role_valid"),
    )

    user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    display_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="owner")
    is_instance_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class Household(TenantScopedMixin, Base):
    """Groups one or more people for joint household-addressed cards."""

    __tablename__ = "households"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_households_workspace_id_id"),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    salutation_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    postal_address: Mapped[str] = mapped_column(Text, nullable=False, default="")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class Person(TenantScopedMixin, Base):
    """Permanent personal or professional contact profile within a workspace."""

    __tablename__ = "people"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_people_workspace_id_id"),
        _composite_fk("household_id", "households", name="fk_people_ws_household"),
        Index("ix_people_workspace_name", "workspace_id", "name"),
        Index("ix_people_workspace_circle", "workspace_id", "circle"),
    )

    household_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    salutation_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    circle: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    history: Mapped[str] = mapped_column(Text, nullable=False, default="")
    private_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    private_notes_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    followup_plan: Mapped[str] = mapped_column(Text, nullable=False, default="")
    geography: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    affiliation: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    position: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    address_source: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    address_source_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    evidence: Mapped[str] = mapped_column(Text, nullable=False, default="")
    evidence_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    connected_date: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    latest_sample: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    keep_in_touch_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_contacted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    extra_links_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    extra_comments_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=100000)
    is_placeholder: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class PersonChannel(TenantScopedMixin, Base):
    """Typed communication channel (email, gmail, linkedin, phone, postal) for a person."""

    __tablename__ = "person_channels"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_person_channels_workspace_id_id"),
        _composite_fk("person_id", "people", name="fk_person_channels_ws_person"),
        Index("ix_person_channels_ws_person", "workspace_id", "person_id"),
        Index("ix_person_channels_ws_type_val", "workspace_id", "channel_type", "value"),
    )

    person_id: Mapped[str] = mapped_column(String(128), nullable=False)
    channel_type: Mapped[str] = mapped_column(String(32), nullable=False)
    label: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    value: Mapped[str] = mapped_column(Text, nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class DirectoryEntry(TenantScopedMixin, Base):
    """Imported external directory record searchable and promotable into ``people``."""

    __tablename__ = "directory_entries"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_directory_entries_workspace_id_id"),
        _composite_fk("promoted_person_id", "people", name="fk_directory_entries_ws_person"),
        Index("ix_directory_entries_ws_name", "workspace_id", "name"),
        Index("ix_directory_entries_ws_org", "workspace_id", "organization"),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    status_at_import: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    organization: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    role_at_export: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    connected_date: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    messages_out_in: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    endorsements: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    linkedin_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    export_email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    promoted_person_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    extra_links_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    extra_comments_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class OccasionDate(TenantScopedMixin, Base):
    """Recurring or one-time occasion date associated with a person."""

    __tablename__ = "occasion_dates"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_occasion_dates_workspace_id_id"),
        _composite_fk("person_id", "people", name="fk_occasion_dates_ws_person"),
        CheckConstraint(
            "occasion_type IN ('birthday', 'anniversary', 'work_anniversary', 'follow_up', 'custom')",
            name="occasion_dates_type_valid",
        ),
        CheckConstraint("recurrence IN ('none', 'annual')", name="occasion_dates_recurrence_valid"),
        Index("ix_occasion_dates_ws_person", "workspace_id", "person_id"),
        Index("ix_occasion_dates_ws_month_day", "workspace_id", "month", "day"),
    )

    person_id: Mapped[str] = mapped_column(String(128), nullable=False)
    occasion_type: Mapped[str] = mapped_column(String(32), nullable=False)
    label: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    raw_date: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    month: Mapped[int | None] = mapped_column(Integer, nullable=True)
    day: Mapped[int | None] = mapped_column(Integer, nullable=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    recurrence: Mapped[str] = mapped_column(String(32), nullable=False, default="annual")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class MediaAsset(TenantScopedMixin, Base):
    """Metadata for a sanitized photo, handwritten signature, or rendered card PNG blob."""

    __tablename__ = "media_assets"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_media_assets_workspace_id_id"),
        Index("ix_media_assets_ws_kind", "workspace_id", "asset_kind"),
    )

    asset_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="photo")
    blob_key: Mapped[str] = mapped_column(String(512), nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), nullable=False, default="image/png")
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    alt_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    caption: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class Signer(TenantScopedMixin, Base):
    """Individual card signer with optional handwritten signature media asset."""

    __tablename__ = "signers"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_signers_workspace_id_id"),
        _composite_fk(
            "signature_media_asset_id",
            "media_assets",
            name="fk_signers_ws_signature_media_asset",
        ),
    )

    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    signature_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    signature_media_asset_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    footer_lines_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    footer_links_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class SignerGroup(TenantScopedMixin, Base):
    """Named sign-off configuration grouping one or more signers and footer metadata."""

    __tablename__ = "signer_groups"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_signer_groups_workspace_id_id"),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    closing_default: Mapped[str] = mapped_column(String(255), nullable=False, default="Warmly,")
    non_signing_names_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    footer_style: Mapped[str] = mapped_column(String(64), nullable=False, default="personal")
    footer_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    footer_lines_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    footer_links_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    style_notes_md: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class SignerGroupMember(TenantScopedMixin, Base):
    """Ordered join record assigning a signer to a signer group."""

    __tablename__ = "signer_group_members"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_signer_group_members_workspace_id_id"),
        UniqueConstraint(
            "workspace_id",
            "signer_group_id",
            "signer_id",
            name="uq_signer_group_members_ws_group_signer",
        ),
        _composite_fk(
            "signer_group_id",
            "signer_groups",
            name="fk_signer_group_members_ws_group",
        ),
        _composite_fk("signer_id", "signers", name="fk_signer_group_members_ws_signer"),
    )

    signer_group_id: Mapped[str] = mapped_column(String(128), nullable=False)
    signer_id: Mapped[str] = mapped_column(String(128), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class WorkspaceCredential(TenantScopedMixin, Base):
    """AEAD-encrypted credential record (SMTP, OAuth tokens, LLM API keys)."""

    __tablename__ = "workspace_credentials"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_workspace_credentials_workspace_id_id"),
        Index("ix_workspace_credentials_ws_purpose", "workspace_id", "purpose"),
    )

    purpose: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    key_version: Mapped[str] = mapped_column(String(32), nullable=False)
    ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class LLMBackend(TenantScopedMixin, Base):
    """Configured workspace LLM driver (local solo CLI or HTTPS API endpoint)."""

    __tablename__ = "llm_backends"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_llm_backends_workspace_id_id"),
        _composite_fk(
            "credential_id",
            "workspace_credentials",
            name="fk_llm_backends_ws_credential",
        ),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    driver_type: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    base_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    credential_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    config_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class Campaign(TenantScopedMixin, Base):
    """Named correspondence campaign isolating per-occasion triage state."""

    __tablename__ = "campaigns"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_campaigns_workspace_id_id"),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    occasion_type: Mapped[str] = mapped_column(String(64), nullable=False, default="holiday")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    default_template: Mapped[str] = mapped_column(
        String(128), nullable=False, default="holiday-classic"
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class CampaignItem(TenantScopedMixin, Base):
    """Per-campaign triage item targeting exactly one person or one household (XOR)."""

    __tablename__ = "campaign_items"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_campaign_items_workspace_id_id"),
        _composite_fk("campaign_id", "campaigns", name="fk_campaign_items_ws_campaign"),
        _composite_fk("person_id", "people", name="fk_campaign_items_ws_person"),
        _composite_fk("household_id", "households", name="fk_campaign_items_ws_household"),
        CheckConstraint(XOR_TARGET_CHECK_SQL, name="campaign_items_target_xor"),
        CheckConstraint(
            "decision IN ('Review', 'Draft', 'Scheduled', 'Sent', 'Hold', 'Skip')",
            name="campaign_items_decision_valid",
        ),
        Index(
            "ix_campaign_items_ws_campaign_decision",
            "workspace_id",
            "campaign_id",
            "wave",
            "decision",
            "sort_order",
        ),
    )

    campaign_id: Mapped[str] = mapped_column(String(128), nullable=False)
    person_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    household_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    wave: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    decision: Mapped[str] = mapped_column(String(32), nullable=False, default="Review")
    note_idea: Mapped[str] = mapped_column(Text, nullable=False, default="")
    note_idea_comment: Mapped[str] = mapped_column(Text, nullable=False, default="")
    approved_detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sent_on: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=100000)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class CardDraft(TenantScopedMixin, Base):
    """Editable correspondence draft targeting exactly one person or household (XOR)."""

    __tablename__ = "card_drafts"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_card_drafts_workspace_id_id"),
        _composite_fk(
            "campaign_item_id",
            "campaign_items",
            name="fk_card_drafts_ws_campaign_item",
        ),
        _composite_fk("person_id", "people", name="fk_card_drafts_ws_person"),
        _composite_fk("household_id", "households", name="fk_card_drafts_ws_household"),
        _composite_fk(
            "signer_group_id",
            "signer_groups",
            name="fk_card_drafts_ws_signer_group",
        ),
        _composite_fk(
            "photo_media_asset_id",
            "media_assets",
            name="fk_card_drafts_ws_photo_media_asset",
        ),
        CheckConstraint(XOR_TARGET_CHECK_SQL, name="card_drafts_target_xor"),
        Index("ix_card_drafts_ws_slug", "workspace_id", "slug"),
        Index("ix_card_drafts_ws_campaign_item", "workspace_id", "campaign_item_id"),
    )

    slug: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    campaign_item_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    person_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    household_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    signer_group_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    photo_media_asset_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    photo_layout: Mapped[str] = mapped_column(String(32), nullable=False, default="none")
    photo_caption: Mapped[str] = mapped_column(Text, nullable=False, default="")
    occasion_type: Mapped[str] = mapped_column(String(64), nullable=False, default="holiday")
    template: Mapped[str] = mapped_column(String(128), nullable=False, default="holiday-classic")
    to_addrs_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    subject: Mapped[str] = mapped_column(Text, nullable=False, default="")
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    subtitle: Mapped[str] = mapped_column(Text, nullable=False, default="")
    salutation: Mapped[str] = mapped_column(Text, nullable=False, default="")
    paragraphs_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    closing: Mapped[str] = mapped_column(Text, nullable=False, default="Warmly,")
    include_signature_image: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    footer_style: Mapped[str] = mapped_column(String(64), nullable=False, default="personal")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class BackgroundJob(TenantScopedMixin, Base):
    """Generic asynchronous worker task (PNG rendering, social publishing, maintenance)."""

    __tablename__ = "background_jobs"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_background_jobs_workspace_id_id"),
        _composite_fk("card_draft_id", "card_drafts", name="fk_background_jobs_ws_card_draft"),
        CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'timed_out')",
            name="background_jobs_status_valid",
        ),
        Index("ix_background_jobs_ws_status", "workspace_id", "status", "created_at"),
    )

    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    card_draft_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    result_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class GenerationJob(TenantScopedMixin, Base):
    """Asynchronous LLM card-draft generation job."""

    __tablename__ = "generation_jobs"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_generation_jobs_workspace_id_id"),
        _composite_fk("card_draft_id", "card_drafts", name="fk_generation_jobs_ws_card_draft"),
        _composite_fk(
            "llm_backend_id",
            "llm_backends",
            name="fk_generation_jobs_ws_llm_backend",
        ),
        CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'timed_out')",
            name="generation_jobs_status_valid",
        ),
        Index("ix_generation_jobs_ws_status", "workspace_id", "status", "created_at"),
    )

    card_draft_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    llm_backend_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    request_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    variants_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class ScheduledJob(TenantScopedMixin, Base):
    """Scheduled outbound email delivery job with nullable ``card_draft_id``."""

    __tablename__ = "scheduled_jobs"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_scheduled_jobs_workspace_id_id"),
        _composite_fk("card_draft_id", "card_drafts", name="fk_scheduled_jobs_ws_card_draft"),
        _composite_fk("person_id", "people", name="fk_scheduled_jobs_ws_person"),
        _composite_fk("household_id", "households", name="fk_scheduled_jobs_ws_household"),
        CheckConstraint(
            "status IN ('scheduled', 'sending', 'sent', 'failed', 'cancelled', 'stale_review_required')",
            name="scheduled_jobs_status_valid",
        ),
        Index("ix_scheduled_jobs_ws_status_send_at", "workspace_id", "status", "send_at"),
    )

    card_draft_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    person_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    household_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    slug: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="scheduled")
    send_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    sending_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    template: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    from_email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    from_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    to_addr: Mapped[str] = mapped_column(Text, nullable=False, default="")
    bcc_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    subject: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_test: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    eml_blob_key: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    sent_eml_blob_key: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    note_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class SentMessage(TenantScopedMixin, Base):
    """Archived outbound email record with nullable ``card_draft_id`` and ``archive_warning``."""

    __tablename__ = "sent_messages"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_sent_messages_workspace_id_id"),
        _composite_fk("card_draft_id", "card_drafts", name="fk_sent_messages_ws_card_draft"),
        _composite_fk(
            "scheduled_job_id",
            "scheduled_jobs",
            name="fk_sent_messages_ws_scheduled_job",
        ),
        _composite_fk("person_id", "people", name="fk_sent_messages_ws_person"),
        _composite_fk("household_id", "households", name="fk_sent_messages_ws_household"),
        Index("ix_sent_messages_ws_sent_at", "workspace_id", "sent_at"),
    )

    card_draft_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    scheduled_job_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    person_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    household_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    slug: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    template: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    from_email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    to_addr: Mapped[str] = mapped_column(Text, nullable=False, default="")
    bcc_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    subject: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_test: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="sent")
    eml_blob_key: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    archive_warning: Mapped[str] = mapped_column(Text, nullable=False, default="")
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class SocialPost(TenantScopedMixin, Base):
    """Published or share-assisted social post associated with an optional card draft and PNG."""

    __tablename__ = "social_posts"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_social_posts_workspace_id_id"),
        _composite_fk("card_draft_id", "card_drafts", name="fk_social_posts_ws_card_draft"),
        _composite_fk("media_asset_id", "media_assets", name="fk_social_posts_ws_media_asset"),
        Index("ix_social_posts_ws_status", "workspace_id", "status"),
    )

    card_draft_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    media_asset_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    visibility: Mapped[str] = mapped_column(String(32), nullable=False, default="connections")
    caption: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    external_post_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    external_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class Interaction(TenantScopedMixin, Base):
    """Unified timeline entry for sent email, scheduled email, social post, or manual touchpoint."""

    __tablename__ = "interactions"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_interactions_workspace_id_id"),
        _composite_fk(
            "sent_message_id",
            "sent_messages",
            name="fk_interactions_ws_sent_message",
        ),
        _composite_fk(
            "social_post_id",
            "social_posts",
            name="fk_interactions_ws_social_post",
        ),
        _composite_fk(
            "scheduled_job_id",
            "scheduled_jobs",
            name="fk_interactions_ws_scheduled_job",
        ),
        Index("ix_interactions_ws_occurred_at", "workspace_id", "occurred_at"),
    )

    interaction_type: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(16), nullable=False, default="outbound")
    subject: Mapped[str] = mapped_column(Text, nullable=False, default="")
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    sent_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    social_post_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    scheduled_job_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class InteractionParticipant(TenantScopedMixin, Base):
    """Historical participant link between an interaction and each participating person."""

    __tablename__ = "interaction_participants"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_interaction_participants_workspace_id_id"),
        UniqueConstraint(
            "workspace_id",
            "interaction_id",
            "person_id",
            name="uq_interaction_participants_ws_interaction_person",
        ),
        _composite_fk(
            "interaction_id",
            "interactions",
            name="fk_interaction_participants_ws_interaction",
        ),
        _composite_fk("person_id", "people", name="fk_interaction_participants_ws_person"),
        Index("ix_interaction_participants_ws_person", "workspace_id", "person_id"),
    )

    interaction_id: Mapped[str] = mapped_column(String(128), nullable=False)
    person_id: Mapped[str] = mapped_column(String(128), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="recipient")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class Invite(Base):
    """Hosted multi-tenant invite code storing only a cryptographic hash and bounded usage counters."""

    __tablename__ = "invites"
    __table_args__ = (
        CheckConstraint("role IN ('owner', 'member')", name="invites_role_valid"),
        CheckConstraint("max_uses >= 1", name="invites_max_uses_positive"),
        CheckConstraint("uses_count >= 0 AND uses_count <= max_uses", name="invites_uses_count_bounds"),
        Index("ix_invites_code_hash", "code_hash", unique=True),
        Index("ix_invites_workspace_id", "workspace_id"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True, default=new_id)
    code_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    workspace_id: Mapped[str | None] = mapped_column(
        String(128),
        ForeignKey("workspaces.id", ondelete="RESTRICT"),
        nullable=True,
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="owner")
    max_uses: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    uses_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_by_user_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class WorkspaceRateLimit(TenantScopedMixin, Base):
    """Persistent per-workspace rate-cap policy for LLM generation and outbound mail."""

    __tablename__ = "workspace_rate_limits"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_workspace_rate_limits_workspace_id_id"),
        UniqueConstraint("workspace_id", "category", name="uq_workspace_rate_limits_ws_category"),
        CheckConstraint(
            "category IN ('llm_generation', 'outbound_mail')",
            name="workspace_rate_limits_category_valid",
        ),
        CheckConstraint("max_requests >= 0", name="workspace_rate_limits_max_requests_nonneg"),
        CheckConstraint("window_seconds >= 1", name="workspace_rate_limits_window_seconds_pos"),
    )

    category: Mapped[str] = mapped_column(String(64), nullable=False)
    max_requests: Mapped[int] = mapped_column(Integer, nullable=False)
    window_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=3600)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class RateLimitEvent(TenantScopedMixin, Base):
    """Persistent multi-process sliding-window quota event for per-workspace rate caps."""

    __tablename__ = "rate_limit_events"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_rate_limit_events_workspace_id_id"),
        CheckConstraint(
            "category IN ('llm_generation', 'outbound_mail')",
            name="rate_limit_events_category_valid",
        ),
        Index("ix_rate_limit_events_ws_cat_created", "workspace_id", "category", "created_at"),
    )

    category: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_user_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class DuplicatePairIgnore(TenantScopedMixin, Base):
    """Dismissed duplicate-person suggestion pair stored in canonical ``(a < b)`` order."""

    __tablename__ = "duplicate_pair_ignores"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_duplicate_pair_ignores_workspace_id_id"),
        UniqueConstraint(
            "workspace_id",
            "person_a_id",
            "person_b_id",
            name="uq_duplicate_pair_ignores_ws_pair",
        ),
        CheckConstraint(
            "person_a_id < person_b_id",
            name="duplicate_pair_ignores_canonical_order",
        ),
        _composite_fk("person_a_id", "people", name="fk_duplicate_pair_ignores_ws_person_a"),
        _composite_fk("person_b_id", "people", name="fk_duplicate_pair_ignores_ws_person_b"),
        Index("ix_duplicate_pair_ignores_ws_person_a", "workspace_id", "person_a_id"),
        Index("ix_duplicate_pair_ignores_ws_person_b", "workspace_id", "person_b_id"),
    )

    person_a_id: Mapped[str] = mapped_column(String(128), nullable=False)
    person_b_id: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


TENANT_SCOPED_MODELS: tuple[type[TenantScopedMixin], ...] = (
    UserMembership,
    Household,
    Person,
    PersonChannel,
    DirectoryEntry,
    OccasionDate,
    MediaAsset,
    Signer,
    SignerGroup,
    SignerGroupMember,
    WorkspaceCredential,
    LLMBackend,
    Campaign,
    CampaignItem,
    CardDraft,
    BackgroundJob,
    GenerationJob,
    ScheduledJob,
    SentMessage,
    SocialPost,
    Interaction,
    InteractionParticipant,
)

TENANT_SCOPED_TABLES: tuple[str, ...] = tuple(
    model.__tablename__ for model in TENANT_SCOPED_MODELS  # type: ignore[attr-defined]
)

ALL_TABLES: tuple[str, ...] = ("workspaces",) + TENANT_SCOPED_TABLES

HOSTED_TENANT_TABLES: tuple[str, ...] = (
    WorkspaceRateLimit.__tablename__,
    RateLimitEvent.__tablename__,
)

HOSTED_OPERATIONAL_TABLES: tuple[str, ...] = (
    Invite.__tablename__,
) + HOSTED_TENANT_TABLES

# Kept pinned to the 0002 migration table set so fresh DB upgrades succeed cleanly.
RLS_PROTECTED_TABLES: tuple[str, ...] = TENANT_SCOPED_TABLES + HOSTED_TENANT_TABLES

ALL_RLS_PROTECTED_TABLES: tuple[str, ...] = RLS_PROTECTED_TABLES + (
    DuplicatePairIgnore.__tablename__,
)
