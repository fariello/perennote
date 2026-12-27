"""Duplicate contact detection, pair-ignore persistence, and atomic person merging."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Any
from urllib.parse import parse_qs, urlparse

from sqlalchemy import delete, or_, select

from .db_session import WorkspaceScopedSession
from .models import (
    CampaignItem,
    CardDraft,
    DirectoryEntry,
    DuplicatePairIgnore,
    Household,
    InteractionParticipant,
    OccasionDate,
    Person,
    PersonChannel,
    ScheduledJob,
    SentMessage,
    utc_now,
)

MERGEABLE_TEXT_FIELDS: tuple[str, ...] = (
    "name",
    "salutation_name",
    "circle",
    "position",
    "affiliation",
    "geography",
    "connected_date",
    "latest_sample",
    "history",
    "private_notes",
    "private_notes_url",
    "followup_plan",
    "address_source",
    "address_source_url",
    "evidence",
    "evidence_url",
)

MERGEABLE_FIELDS: tuple[str, ...] = MERGEABLE_TEXT_FIELDS + (
    "household_id",
    "keep_in_touch_days",
    "is_placeholder",
)

_MATCH_PRIORITY: dict[str, int] = {
    "email": 100,
    "linkedin": 90,
    "facebook": 85,
    "instagram": 85,
    "social": 70,
    "website": 60,
    "phone": 55,
    "name": 50,
}

_MATCH_LABELS: dict[str, str] = {
    "name": "Same name",
    "email": "Same email",
    "linkedin": "Same LinkedIn",
    "facebook": "Same Facebook",
    "instagram": "Same Instagram",
    "social": "Same social profile",
    "website": "Same website",
    "phone": "Same phone",
}


def canonical_pair(person_id_1: str, person_id_2: str) -> tuple[str, str]:
    """Return a canonical ``(a, b)`` ordering with ``a < b``."""
    a = person_id_1.strip()
    b = person_id_2.strip()
    if not a or not b or a == b:
        raise ValueError("Duplicate pair requires two distinct non-empty person IDs.")
    return (a, b) if a < b else (b, a)


def normalize_name(raw: str | None) -> str:
    text = (raw or "").strip().lower()
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"^[^\w]+|[^\w]+$", "", text)
    return text


def normalize_email(raw: str | None) -> str:
    text = (raw or "").strip().lower()
    if text.startswith("mailto:"):
        text = text[7:].strip()
    if "@" not in text:
        return ""
    return text


def normalize_phone(raw: str | None) -> str:
    digits = re.sub(r"\D+", "", raw or "")
    if len(digits) < 7:
        return ""
    if len(digits) > 10 and digits.startswith("1") and len(digits) == 11:
        return digits[1:]
    return digits


def _parse_url_like(raw: str) -> tuple[str, str, dict[str, list[str]]] | None:
    text = raw.strip()
    if not text:
        return None
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", text):
        if "." in text and " " not in text and "@" not in text:
            text = "https://" + text
        else:
            return None
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    for prefix in ("www.", "m.", "mobile."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
    path = re.sub(r"/+", "/", parsed.path or "").rstrip("/").lower()
    qs = parse_qs(parsed.query or "")
    return host, path, qs


def _extract_social_key(raw: str | None, channel_type: str = "", label: str = "") -> tuple[str, str] | None:
    """Return ``(kind, canonical_value)`` for LinkedIn/Facebook/Instagram/other URLs."""
    text = (raw or "").strip()
    if not text:
        return None
    ctype = (channel_type or "").strip().lower()
    lbl = (label or "").strip().lower()

    parsed = _parse_url_like(text)
    if parsed is not None:
        host, path, qs = parsed
        if host == "linkedin.com" or host.endswith(".linkedin.com"):
            if path and path not in ("/in", "/pub", "/company"):
                return "linkedin", f"linkedin:{path}"
            return None
        if host in ("facebook.com", "fb.com") or host.endswith(".facebook.com"):
            if path == "/profile.php" and qs.get("id"):
                return "facebook", f"facebook:id={qs['id'][0].strip().lower()}"
            if path and path != "/":
                return "facebook", f"facebook:{path}"
            return None
        if host == "instagram.com" or host.endswith(".instagram.com"):
            handle = path.lstrip("/").split("/", 1)[0]
            if handle:
                return "instagram", f"instagram:{handle}"
            return None
        if ctype in ("social", "website") and path:
            return ctype, f"{host}{path}"
        if ctype == "website" and host:
            return "website", host
        return None

    # Handle bare @handles when the channel type or label explicitly identifies the platform.
    bare = text.lstrip("@").strip().lower()
    if not bare or " " in bare:
        return None
    platform_hint = f"{ctype} {lbl}"
    if "instagram" in platform_hint or ctype == "instagram":
        return "instagram", f"instagram:{bare}"
    if "facebook" in platform_hint or ctype == "facebook":
        return "facebook", f"facebook:/{bare}"
    if "linkedin" in platform_hint or ctype == "linkedin":
        slug = bare if bare.startswith("/in/") else f"/in/{bare.lstrip('/')}"
        return "linkedin", f"linkedin:{slug}"
    return None


def _person_match_keys(person: Person, channels: list[PersonChannel]) -> list[tuple[str, str, str]]:
    """Return ``(kind, normalized_key, display_value)`` tuples for a person."""
    keys: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(kind: str, key: str, display: str) -> None:
        if not key or (kind, key) in seen:
            return
        seen.add((kind, key))
        keys.append((kind, key, display.strip()))

    norm_name = normalize_name(person.name)
    if norm_name:
        _add("name", f"name:{norm_name}", person.name)

    for ch in channels:
        ctype = (ch.channel_type or "").strip().lower()
        val = (ch.value or "").strip()
        if not val:
            continue
        if ctype in ("email", "work_email"):
            ne = normalize_email(val)
            if ne:
                _add("email", f"email:{ne}", val)
        elif ctype == "phone":
            np = normalize_phone(val)
            if np:
                _add("phone", f"phone:{np}", val)
        else:
            social = _extract_social_key(val, ctype, ch.label)
            if social is not None:
                kind, skey = social
                _add(kind, skey, val)

    # Also check extra_links_json for LinkedIn/Facebook/Instagram profile URLs.
    try:
        extra_links = json.loads(person.extra_links_json or "{}")
    except json.JSONDecodeError:
        extra_links = {}
    if isinstance(extra_links, dict):
        for k, v in extra_links.items():
            if not isinstance(v, str):
                continue
            social = _extract_social_key(v, str(k), str(k))
            if social is not None and social[0] in ("linkedin", "facebook", "instagram"):
                _add(social[0], social[1], v)

    return keys


def _directory_match_keys(entry: DirectoryEntry) -> list[tuple[str, str, str]]:
    keys: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(kind: str, key: str, display: str) -> None:
        if not key or (kind, key) in seen:
            return
        seen.add((kind, key))
        keys.append((kind, key, display.strip()))

    norm_name = normalize_name(entry.name)
    if norm_name:
        _add("name", f"name:{norm_name}", entry.name)

    if entry.export_email:
        ne = normalize_email(entry.export_email)
        if ne:
            _add("email", f"email:{ne}", entry.export_email)

    if entry.linkedin_url:
        social = _extract_social_key(entry.linkedin_url, "linkedin", "linkedin")
        if social is not None:
            _add(social[0], social[1], entry.linkedin_url)

    try:
        extra_links = json.loads(entry.extra_links_json or "{}")
    except json.JSONDecodeError:
        extra_links = {}
    if isinstance(extra_links, dict):
        for k, v in extra_links.items():
            if not isinstance(v, str):
                continue
            social = _extract_social_key(v, str(k), str(k))
            if social is not None and social[0] in ("linkedin", "facebook", "instagram"):
                _add(social[0], social[1], v)

    return keys


def _person_summary(person: Person, channels: list[PersonChannel]) -> dict[str, Any]:
    emails = [c.value for c in channels if c.channel_type in ("email", "work_email") and c.value.strip()]
    primary_email = next(
        (c.value for c in channels if c.channel_type == "email" and c.is_primary and c.value.strip()),
        emails[0] if emails else "",
    )
    return {
        "id": person.id,
        "name": person.name,
        "circle": person.circle,
        "affiliation": person.affiliation,
        "position": person.position,
        "geography": person.geography,
        "primary_email": primary_email,
        "channel_count": len(channels),
    }


def _merge_json_dicts(raw_a: str | None, raw_b: str | None, *, join_values: bool) -> str:
    def _load(raw: str | None) -> dict[str, str]:
        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items() if str(k).strip() and str(v).strip()}

    merged = _load(raw_a)
    other = _load(raw_b)
    for k, v in other.items():
        if k not in merged:
            merged[k] = v
        elif merged[k].strip() != v.strip():
            if join_values:
                merged[k] = f"{merged[k].strip()}\n\n{v.strip()}"
    return json.dumps(merged, sort_keys=True, ensure_ascii=False)


def _channel_dedupe_key(ch: PersonChannel) -> tuple[str, str]:
    ctype = (ch.channel_type or "").strip().lower()
    val = (ch.value or "").strip()
    if ctype in ("email", "work_email"):
        ne = normalize_email(val)
        return (ctype, ne or val.lower())
    if ctype == "phone":
        np = normalize_phone(val)
        return (ctype, np or re.sub(r"\s+", "", val.lower()))
    social = _extract_social_key(val, ctype, ch.label)
    if social is not None:
        return (social[0], social[1])
    return (ctype, val.lower())


def _occasion_dedupe_key(occ: OccasionDate) -> tuple[str, int | None, int | None, int | None, str]:
    return (
        (occ.occasion_type or "").strip().lower(),
        occ.month,
        occ.day,
        occ.year,
        (occ.raw_date or "").strip().lower(),
    )


def find_duplicate_suggestions(
    session: WorkspaceScopedSession,
    *,
    include_ignored: bool = False,
) -> list[dict[str, Any]]:
    """Find potential duplicate ``Person`` pairs across the workspace."""
    people = list(session.scalars(select(Person).order_by(Person.created_at.asc(), Person.id.asc())).all())
    by_id: dict[str, Person] = {p.id: p for p in people}
    channels_by_person: dict[str, list[PersonChannel]] = defaultdict(list)
    for ch in session.scalars(select(PersonChannel)).all():
        channels_by_person[ch.person_id].append(ch)

    ignores = {
        (row.person_a_id, row.person_b_id): row
        for row in session.scalars(select(DuplicatePairIgnore)).all()
    }

    inverted: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for p in people:
        for kind, key, display in _person_match_keys(p, channels_by_person.get(p.id, [])):
            inverted[key].append((p.id, kind, display))

    pair_reasons: dict[tuple[str, str], dict[tuple[str, str], dict[str, str]]] = defaultdict(dict)
    for key, entries in inverted.items():
        if len(entries) < 2:
            continue
        unique_ids = sorted({pid for pid, _kind, _display in entries})
        if len(unique_ids) < 2:
            continue
        display_by_id = {pid: (kind, disp) for pid, kind, disp in entries}
        for i in range(len(unique_ids)):
            for j in range(i + 1, len(unique_ids)):
                pa, pb = unique_ids[i], unique_ids[j]
                kind, disp = display_by_id[pa]
                pair_reasons[(pa, pb)][(kind, key)] = {
                    "kind": kind,
                    "label": _MATCH_LABELS.get(kind, f"Same {kind}"),
                    "value": disp,
                }

    results: list[dict[str, Any]] = []
    for (pa, pb), reason_map in pair_reasons.items():
        ignored_row = ignores.get((pa, pb))
        if ignored_row is not None and not include_ignored:
            continue
        reasons = sorted(
            reason_map.values(),
            key=lambda r: (-_MATCH_PRIORITY.get(r["kind"], 0), r["label"], r["value"].lower()),
        )
        score = sum(_MATCH_PRIORITY.get(r["kind"], 10) for r in reasons)
        results.append(
            {
                "person_a_id": pa,
                "person_b_id": pb,
                "person_a": _person_summary(by_id[pa], channels_by_person.get(pa, [])),
                "person_b": _person_summary(by_id[pb], channels_by_person.get(pb, [])),
                "match_reasons": reasons,
                "score": score,
                "ignored": ignored_row is not None,
                "ignored_reason": ignored_row.reason if ignored_row is not None else "",
            }
        )

    results.sort(
        key=lambda item: (
            item["ignored"],
            -item["score"],
            item["person_a"]["name"].lower(),
            item["person_b"]["name"].lower(),
        )
    )
    return results


def find_duplicates_for_directory_entry(
    session: WorkspaceScopedSession,
    entry: DirectoryEntry,
) -> list[dict[str, Any]]:
    """Return existing ``Person`` rows that may duplicate a directory entry."""
    dir_keys = _directory_match_keys(entry)
    if not dir_keys:
        return []
    dir_key_map = {key: (kind, disp) for kind, key, disp in dir_keys}

    people = list(session.scalars(select(Person)).all())
    channels_by_person: dict[str, list[PersonChannel]] = defaultdict(list)
    for ch in session.scalars(select(PersonChannel)).all():
        channels_by_person[ch.person_id].append(ch)

    matches: list[dict[str, Any]] = []
    for p in people:
        reasons: list[dict[str, str]] = []
        seen_reason_keys: set[str] = set()
        for kind, key, disp in _person_match_keys(p, channels_by_person.get(p.id, [])):
            if key in dir_key_map and key not in seen_reason_keys:
                seen_reason_keys.add(key)
                reasons.append(
                    {
                        "kind": kind,
                        "label": _MATCH_LABELS.get(kind, f"Same {kind}"),
                        "value": disp,
                    }
                )
        if not reasons:
            continue
        reasons.sort(
            key=lambda r: (-_MATCH_PRIORITY.get(r["kind"], 0), r["label"], r["value"].lower())
        )
        score = sum(_MATCH_PRIORITY.get(r["kind"], 10) for r in reasons)
        matches.append(
            {
                "person": _person_summary(p, channels_by_person.get(p.id, [])),
                "match_reasons": reasons,
                "score": score,
            }
        )

    matches.sort(key=lambda m: (-m["score"], m["person"]["name"].lower()))
    return matches


def merge_people(
    session: WorkspaceScopedSession,
    *,
    keep_person_id: str,
    merge_person_id: str,
    field_overrides: dict[str, Any] | None = None,
) -> tuple[Person, dict[str, int]]:
    """Atomically merge ``merge_person_id`` into ``keep_person_id`` within one workspace."""
    if keep_person_id == merge_person_id:
        raise ValueError("Cannot merge a person into themselves.")

    keep = session.scalars(select(Person).where(Person.id == keep_person_id)).first()
    source = session.scalars(select(Person).where(Person.id == merge_person_id)).first()
    if keep is None or source is None:
        raise LookupError("One or both contacts were not found in this workspace.")

    now = utc_now()
    overrides = dict(field_overrides or {})

    # 1. Resolve scalar fields (auto-merge identical or single-sided; apply overrides for conflicts).
    for field in MERGEABLE_TEXT_FIELDS:
        if field in overrides:
            val = str(overrides[field] or "")
            if field == "name":
                val = val.strip()
                if not val:
                    raise ValueError("Merged contact name cannot be blank.")
            setattr(keep, field, val)
        else:
            keep_val = (getattr(keep, field) or "").strip()
            src_val = (getattr(source, field) or "").strip()
            if not keep_val and src_val:
                setattr(keep, field, getattr(source, field))

    if "household_id" in overrides:
        raw_hh = overrides["household_id"]
        if raw_hh in (None, ""):
            keep.household_id = None
        else:
            hh = session.scalars(select(Household).where(Household.id == str(raw_hh))).first()
            if hh is None:
                raise LookupError("Selected household was not found in this workspace.")
            keep.household_id = hh.id
    elif keep.household_id is None and source.household_id is not None:
        keep.household_id = source.household_id

    if "keep_in_touch_days" in overrides:
        raw_kit = overrides["keep_in_touch_days"]
        if raw_kit in (None, ""):
            keep.keep_in_touch_days = None
        else:
            kit = int(raw_kit)
            if kit < 1:
                raise ValueError("keep_in_touch_days must be >= 1.")
            keep.keep_in_touch_days = kit
    elif keep.keep_in_touch_days is None and source.keep_in_touch_days is not None:
        keep.keep_in_touch_days = source.keep_in_touch_days

    if "is_placeholder" in overrides:
        keep.is_placeholder = bool(overrides["is_placeholder"])
    else:
        keep.is_placeholder = bool(keep.is_placeholder and source.is_placeholder)

    if source.last_contacted_at is not None and (
        keep.last_contacted_at is None or source.last_contacted_at > keep.last_contacted_at
    ):
        keep.last_contacted_at = source.last_contacted_at

    keep.sort_order = min(keep.sort_order, source.sort_order)
    keep.extra_links_json = _merge_json_dicts(
        keep.extra_links_json, source.extra_links_json, join_values=False
    )
    keep.extra_comments_json = _merge_json_dicts(
        keep.extra_comments_json, source.extra_comments_json, join_values=True
    )
    keep.updated_at = now

    stats: dict[str, int] = {
        "channels_moved": 0,
        "channels_deduped": 0,
        "occasions_moved": 0,
        "occasions_deduped": 0,
        "directory_entries_repointed": 0,
        "campaign_items_repointed": 0,
        "campaign_items_merged": 0,
        "drafts_repointed": 0,
        "scheduled_jobs_repointed": 0,
        "sent_messages_repointed": 0,
        "interactions_repointed": 0,
        "interactions_deduped": 0,
        "ignores_removed": 0,
    }

    # 2. Merge and deduplicate person_channels.
    keep_channels = list(
        session.scalars(select(PersonChannel).where(PersonChannel.person_id == keep.id)).all()
    )
    src_channels = list(
        session.scalars(select(PersonChannel).where(PersonChannel.person_id == source.id)).all()
    )
    keep_ch_map: dict[tuple[str, str], PersonChannel] = {
        _channel_dedupe_key(ch): ch for ch in keep_channels
    }
    has_primary_email = any(
        ch.channel_type == "email" and ch.is_primary for ch in keep_channels
    )
    for ch in src_channels:
        key = _channel_dedupe_key(ch)
        if key in keep_ch_map:
            existing_ch = keep_ch_map[key]
            if ch.verified and not existing_ch.verified:
                existing_ch.verified = True
                existing_ch.updated_at = now
            if ch.is_primary and existing_ch.channel_type == "email" and not has_primary_email:
                existing_ch.is_primary = True
                has_primary_email = True
                existing_ch.updated_at = now
            session.delete(ch)
            stats["channels_deduped"] += 1
        else:
            ch.person_id = keep.id
            if ch.channel_type == "email" and ch.is_primary:
                if has_primary_email:
                    ch.is_primary = False
                else:
                    has_primary_email = True
            ch.updated_at = now
            keep_ch_map[key] = ch
            stats["channels_moved"] += 1

    # 3. Merge and deduplicate occasion_dates.
    keep_occasions = list(
        session.scalars(select(OccasionDate).where(OccasionDate.person_id == keep.id)).all()
    )
    src_occasions = list(
        session.scalars(select(OccasionDate).where(OccasionDate.person_id == source.id)).all()
    )
    keep_occ_keys = {_occasion_dedupe_key(o) for o in keep_occasions}
    for occ in src_occasions:
        okey = _occasion_dedupe_key(occ)
        if okey in keep_occ_keys:
            session.delete(occ)
            stats["occasions_deduped"] += 1
        else:
            occ.person_id = keep.id
            occ.updated_at = now
            keep_occ_keys.add(okey)
            stats["occasions_moved"] += 1

    # 4. Re-point directory_entries.promoted_person_id.
    for dentry in session.scalars(
        select(DirectoryEntry).where(DirectoryEntry.promoted_person_id == source.id)
    ).all():
        dentry.promoted_person_id = keep.id
        dentry.updated_at = now
        stats["directory_entries_repointed"] += 1

    # 5. Re-point campaign_items and card_drafts together via ORM so bidirectional
    # target-match validation passes cleanly on flush.
    keep_items_by_campaign = {
        ci.campaign_id: ci
        for ci in session.scalars(select(CampaignItem).where(CampaignItem.person_id == keep.id)).all()
    }
    src_items = list(
        session.scalars(select(CampaignItem).where(CampaignItem.person_id == source.id)).all()
    )
    repointed_draft_ids: set[str] = set()
    items_to_delete: list[CampaignItem] = []

    for src_item in src_items:
        linked_drafts = list(
            session.scalars(select(CardDraft).where(CardDraft.campaign_item_id == src_item.id)).all()
        )
        existing_item = keep_items_by_campaign.get(src_item.campaign_id)
        if existing_item is not None:
            for attr in ("wave", "note_idea", "note_idea_comment", "approved_detail", "sent_on"):
                kval = (getattr(existing_item, attr) or "").strip()
                sval = (getattr(src_item, attr) or "").strip()
                if not kval and sval:
                    setattr(existing_item, attr, getattr(src_item, attr))
            existing_item.updated_at = now
            for draft in linked_drafts:
                draft.campaign_item_id = existing_item.id
                draft.person_id = keep.id
                draft.household_id = None
                draft.updated_at = now
                repointed_draft_ids.add(draft.id)
                stats["drafts_repointed"] += 1
            items_to_delete.append(src_item)
            stats["campaign_items_merged"] += 1
        else:
            src_item.person_id = keep.id
            src_item.household_id = None
            src_item.updated_at = now
            for draft in linked_drafts:
                draft.person_id = keep.id
                draft.household_id = None
                draft.updated_at = now
                repointed_draft_ids.add(draft.id)
                stats["drafts_repointed"] += 1
            keep_items_by_campaign[src_item.campaign_id] = src_item
            stats["campaign_items_repointed"] += 1

    # Re-point remaining ad-hoc or unlinked drafts targeting source.
    for draft in session.scalars(select(CardDraft).where(CardDraft.person_id == source.id)).all():
        if draft.id not in repointed_draft_ids:
            draft.person_id = keep.id
            draft.household_id = None
            draft.updated_at = now
            stats["drafts_repointed"] += 1

    # Flush draft re-pointing before deleting merged campaign_items (RESTRICT FK).
    if items_to_delete:
        session.flush()
        for item in items_to_delete:
            session.delete(item)

    # 6. Re-point scheduled_jobs and sent_messages.
    for job in session.scalars(select(ScheduledJob).where(ScheduledJob.person_id == source.id)).all():
        job.person_id = keep.id
        job.updated_at = now
        stats["scheduled_jobs_repointed"] += 1

    for sm in session.scalars(select(SentMessage).where(SentMessage.person_id == source.id)).all():
        sm.person_id = keep.id
        sm.updated_at = now
        stats["sent_messages_repointed"] += 1

    # 7. Re-point interaction_participants without violating unique (ws, interaction, person).
    keep_inter_ids = set(
        session.scalars(
            select(InteractionParticipant.interaction_id).where(
                InteractionParticipant.person_id == keep.id
            )
        ).all()
    )
    for part in session.scalars(
        select(InteractionParticipant).where(InteractionParticipant.person_id == source.id)
    ).all():
        if part.interaction_id in keep_inter_ids:
            session.delete(part)
            stats["interactions_deduped"] += 1
        else:
            part.person_id = keep.id
            keep_inter_ids.add(part.interaction_id)
            stats["interactions_repointed"] += 1

    # 8. Remove duplicate_pair_ignores rows referencing source (RESTRICT FK).
    del_res = session.execute(
        delete(DuplicatePairIgnore).where(
            or_(
                DuplicatePairIgnore.person_a_id == source.id,
                DuplicatePairIgnore.person_b_id == source.id,
            )
        )
    )
    stats["ignores_removed"] = int(getattr(del_res, "rowcount", 0) or 0)

    session.flush()
    session.delete(source)
    session.flush()
    return keep, stats
