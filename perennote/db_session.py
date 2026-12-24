"""SQLAlchemy 2.0 engine factory, ``WorkspaceScopedSession``, and system session helpers.

Enforces three structural safety guarantees:
1. SQLite connections always enable ``PRAGMA foreign_keys = ON``,
   ``PRAGMA busy_timeout = 5000``, and ``PRAGMA journal_mode = WAL`` on
   file-backed databases.
2. ``WorkspaceScopedSession`` scopes ORM ``SELECT`` (via ``with_loader_criteria``
   with ``include_aliases=True``), ``UPDATE``, and ``DELETE`` statements to
   ``workspace_id``, validates ``workspace_id`` ownership on ``new``, ``dirty``,
   and ``deleted`` objects in ``before_flush``, refuses unscoped raw SQL, and
   emits parameterized ``SELECT set_config('app.workspace_id', :wid, true)`` on
   PostgreSQL transaction begin without string interpolation.
3. Bidirectional transaction-level target-match validation guarantees that
   whenever ``card_drafts.campaign_item_id`` is non-null, ``card_drafts`` and
   its linked ``campaign_items`` row share identical
   ``(workspace_id, person_id, household_id)`` across both ``card_drafts``
   writes and ``campaign_items`` updates.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
import os
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event, inspect, or_, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria
from sqlalchemy.orm.context import FromStatement
from sqlalchemy.sql import Select
from sqlalchemy.sql.dml import Delete, Insert, Update
from sqlalchemy.sql.elements import TextClause
from sqlalchemy.sql.selectable import TextualSelect

from .models import (
    CampaignItem,
    CardDraft,
    TenantScopedMixin,
    Workspace,
)


class TenantIsolationError(PermissionError):
    """Raised when an operation attempts to cross or bypass workspace tenant boundaries."""


class TargetMismatchError(ValueError):
    """Raised when a ``CardDraft`` and its linked ``CampaignItem`` disagree on target."""


def resolve_database_url(
    database_url: str | None = None,
    *,
    data_dir: Path | str | None = None,
) -> str:
    """Resolve the SQLAlchemy database URL from explicit argument or environment variables."""
    if database_url and database_url.strip():
        return database_url.strip()
    env_url = (os.environ.get("PERENNOTE_DATABASE_URL") or "").strip()
    if env_url:
        return env_url
    raw_dir = data_dir or os.environ.get("PERENNOTE_DATA_DIR") or str(Path.cwd() / "data")
    base = Path(raw_dir).expanduser().resolve()
    db_path = base / "db" / "perennote.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{db_path}"


def configure_sqlite_connection(dbapi_connection: Any, _connection_record: Any) -> None:
    """Apply required SQLite PRAGMAs on every new DB-API connection."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA busy_timeout = 5000")
        cursor.execute("PRAGMA journal_mode = WAL")
    finally:
        cursor.close()


def create_db_engine(database_url: str, **engine_kwargs: Any) -> Engine:
    """Create a SQLAlchemy 2.0 engine configured for SQLite WAL or PostgreSQL."""
    if not database_url or not database_url.strip():
        raise ValueError("database_url must be a non-empty SQLAlchemy URL.")
    kwargs = dict(engine_kwargs)
    kwargs.setdefault("future", True)
    engine = create_engine(database_url.strip(), **kwargs)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", configure_sqlite_connection)
    return engine


def _apply_pg_workspace_context(connection: Connection, workspace_id: str) -> None:
    """Bind ``app.workspace_id`` transaction-locally on PostgreSQL using bind parameters."""
    if connection.dialect.name == "postgresql":
        connection.execute(
            text("SELECT set_config('app.workspace_id', :wid, true)"),
            {"wid": workspace_id},
        )


def _targets_match(draft: CardDraft, item: CampaignItem) -> bool:
    return (
        draft.workspace_id == item.workspace_id
        and draft.person_id == item.person_id
        and draft.household_id == item.household_id
    )


def _find_campaign_item_in_session(
    session: Session,
    workspace_id: str,
    campaign_item_id: str,
) -> CampaignItem | None:
    deleted = set(session.deleted)
    for obj in list(session.new) + list(session.identity_map.values()):
        if isinstance(obj, CampaignItem) and obj not in deleted:
            if obj.id == campaign_item_id and obj.workspace_id == workspace_id:
                return obj
    with session.no_autoflush:
        stmt = select(CampaignItem).where(
            CampaignItem.workspace_id == workspace_id,
            CampaignItem.id == campaign_item_id,
        )
        return session.scalars(stmt).first()


def _find_linked_drafts_in_session(
    session: Session,
    workspace_id: str,
    campaign_item_id: str,
) -> list[CardDraft]:
    deleted = set(session.deleted)
    by_id: dict[str, CardDraft] = {}

    with session.no_autoflush:
        stmt = select(CardDraft).where(
            CardDraft.workspace_id == workspace_id,
            CardDraft.campaign_item_id == campaign_item_id,
        )
        for row in session.scalars(stmt).all():
            if row not in deleted:
                by_id[row.id] = row

    for obj in list(session.new) + list(session.identity_map.values()):
        if isinstance(obj, CardDraft) and obj not in deleted:
            if obj.campaign_item_id == campaign_item_id and obj.workspace_id == workspace_id:
                by_id[obj.id] = obj
            elif obj.id in by_id and obj.campaign_item_id != campaign_item_id:
                by_id.pop(obj.id, None)

    return list(by_id.values())


def _validate_target_matches_in_flush(session: Session) -> None:
    """Enforce bidirectional ``CardDraft`` <-> ``CampaignItem`` target equality in ``before_flush``."""
    deleted = set(session.deleted)

    # Direction 1: any newly inserted or updated CardDraft with campaign_item_id.
    for obj in list(session.new) + list(session.dirty):
        if isinstance(obj, CardDraft) and obj not in deleted:
            if obj.campaign_item_id is None:
                continue
            item = _find_campaign_item_in_session(session, obj.workspace_id, obj.campaign_item_id)
            if item is None:
                raise TargetMismatchError(
                    f"CardDraft {obj.id!r} references missing CampaignItem {obj.campaign_item_id!r} "
                    f"in workspace {obj.workspace_id!r}."
                )
            if not _targets_match(obj, item):
                raise TargetMismatchError(
                    f"CardDraft {obj.id!r} target (person_id={obj.person_id!r}, "
                    f"household_id={obj.household_id!r}) does not match linked CampaignItem "
                    f"{item.id!r} target (person_id={item.person_id!r}, "
                    f"household_id={item.household_id!r})."
                )

    # Direction 2: any updated CampaignItem whose target changed while linked drafts exist.
    for obj in list(session.dirty):
        if isinstance(obj, CampaignItem) and obj not in deleted:
            linked_drafts = _find_linked_drafts_in_session(session, obj.workspace_id, obj.id)
            for draft in linked_drafts:
                if not _targets_match(draft, obj):
                    raise TargetMismatchError(
                        f"CampaignItem {obj.id!r} target update (person_id={obj.person_id!r}, "
                        f"household_id={obj.household_id!r}) disagrees with linked CardDraft "
                        f"{draft.id!r} target (person_id={draft.person_id!r}, "
                        f"household_id={draft.household_id!r})."
                    )


def _assert_no_db_target_mismatches(session: Session, workspace_id: str | None = None) -> None:
    """Verify no linked ``card_drafts`` and ``campaign_items`` disagree after bulk updates."""
    mismatch_pred = or_(
        CardDraft.workspace_id != CampaignItem.workspace_id,
        (CardDraft.person_id.is_(None) & CampaignItem.person_id.is_not(None)),
        (CardDraft.person_id.is_not(None) & CampaignItem.person_id.is_(None)),
        (
            CardDraft.person_id.is_not(None)
            & CampaignItem.person_id.is_not(None)
            & (CardDraft.person_id != CampaignItem.person_id)
        ),
        (CardDraft.household_id.is_(None) & CampaignItem.household_id.is_not(None)),
        (CardDraft.household_id.is_not(None) & CampaignItem.household_id.is_(None)),
        (
            CardDraft.household_id.is_not(None)
            & CampaignItem.household_id.is_not(None)
            & (CardDraft.household_id != CampaignItem.household_id)
        ),
    )
    stmt = (
        select(CardDraft.id, CampaignItem.id)
        .join(
            CampaignItem,
            (CardDraft.campaign_item_id == CampaignItem.id)
            & (CardDraft.workspace_id == CampaignItem.workspace_id),
        )
        .where(CardDraft.campaign_item_id.is_not(None), mismatch_pred)
    )
    if workspace_id is not None:
        stmt = stmt.where(CardDraft.workspace_id == workspace_id)
    with session.no_autoflush:
        row = session.execute(stmt.limit(1)).first()
    if row is not None:
        raise TargetMismatchError(
            f"Bulk update caused target mismatch between CardDraft {row[0]!r} "
            f"and CampaignItem {row[1]!r}."
        )


def _extract_dml_values(stmt: Update) -> dict[str, Any]:
    raw_values = getattr(stmt, "_values", None)
    if not raw_values:
        return {}
    extracted: dict[str, Any] = {}
    for col, val in raw_values.items():
        col_name = getattr(col, "name", str(col))
        extracted[col_name] = getattr(val, "value", val)
    return extracted


def _iter_param_dicts(parameters: Any) -> Iterator[Mapping[str, Any]]:
    if isinstance(parameters, Mapping):
        yield parameters
    elif isinstance(parameters, Sequence) and not isinstance(parameters, (str, bytes, bytearray)):
        for entry in parameters:
            if isinstance(entry, Mapping):
                yield entry


def _execute_and_verify_target_matches(
    orm_execute_state: ORMExecuteState,
    *,
    workspace_id: str | None = None,
) -> Any:
    session = orm_execute_state.session
    with session.begin_nested():
        result = orm_execute_state.invoke_statement()
        _assert_no_db_target_mismatches(session, workspace_id=workspace_id)
        return result


class WorkspaceScopedSession(Session):
    """Mandatory tenant-scoped SQLAlchemy session bound to exactly one ``workspace_id``."""

    def __init__(self, *args: Any, workspace_id: str, **kwargs: Any) -> None:
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise ValueError("WorkspaceScopedSession requires a non-empty workspace_id.")
        self.workspace_id: str = workspace_id.strip()
        super().__init__(*args, **kwargs)


class SystemSession(Session):
    """Explicit unscoped SQLAlchemy session for workers, pre-login lookups, and migrators."""

    def __init__(self, *args: Any, reason: str, **kwargs: Any) -> None:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("open_system_session requires a non-empty reason.")
        self.system_reason: str = reason.strip()
        super().__init__(*args, **kwargs)


@event.listens_for(WorkspaceScopedSession, "after_begin")
def _ws_after_begin(
    session: WorkspaceScopedSession,
    _transaction: Any,
    connection: Connection,
) -> None:
    _apply_pg_workspace_context(connection, session.workspace_id)


@event.listens_for(WorkspaceScopedSession, "do_orm_execute")
def _ws_do_orm_execute(orm_execute_state: ORMExecuteState) -> Any:
    session = orm_execute_state.session
    if not isinstance(session, WorkspaceScopedSession):
        return None

    wid = session.workspace_id
    stmt = orm_execute_state.statement

    # Reject raw SQL text() and textual selects unconditionally on scoped sessions.
    if isinstance(stmt, (TextClause, TextualSelect, FromStatement)):
        raise TenantIsolationError(
            "Unscoped raw SQL statements are not allowed on WorkspaceScopedSession."
        )

    if not orm_execute_state.is_orm_statement:
        raise TenantIsolationError(
            "Non-ORM or unscoped Core SQL statements are not allowed on WorkspaceScopedSession."
        )

    if orm_execute_state.is_select and isinstance(stmt, Select):
        orm_execute_state.statement = stmt.options(
            with_loader_criteria(
                TenantScopedMixin,
                lambda cls: cls.workspace_id == wid,
                include_aliases=True,
            ),
            with_loader_criteria(
                Workspace,
                lambda cls: cls.id == wid,
                include_aliases=True,
            ),
        )
        return None

    if orm_execute_state.is_update and isinstance(stmt, Update):
        target_table = stmt.table
        if "workspace_id" in target_table.c:
            values = _extract_dml_values(stmt)
            if "workspace_id" in values and values["workspace_id"] != wid:
                raise TenantIsolationError(
                    "Cannot change workspace_id across tenants via WorkspaceScopedSession."
                )
            for param_row in _iter_param_dicts(orm_execute_state.parameters):
                if "workspace_id" in param_row and param_row["workspace_id"] != wid:
                    raise TenantIsolationError(
                        "Cannot change workspace_id across tenants via WorkspaceScopedSession."
                    )
            orm_execute_state.statement = stmt.where(target_table.c.workspace_id == wid)
        elif target_table.name == Workspace.__tablename__:
            values = _extract_dml_values(stmt)
            if "id" in values and values["id"] != wid:
                raise TenantIsolationError(
                    "Cannot change workspace id via WorkspaceScopedSession."
                )
            for param_row in _iter_param_dicts(orm_execute_state.parameters):
                if "id" in param_row and param_row["id"] != wid:
                    raise TenantIsolationError(
                        "Cannot change workspace id via WorkspaceScopedSession."
                    )
            orm_execute_state.statement = stmt.where(target_table.c.id == wid)
        else:
            raise TenantIsolationError(
                f"Table {target_table.name!r} is not tenant-scoped for WorkspaceScopedSession."
            )

        if target_table.name in (CampaignItem.__tablename__, CardDraft.__tablename__):
            return _execute_and_verify_target_matches(orm_execute_state, workspace_id=wid)
        return None

    if orm_execute_state.is_delete and isinstance(stmt, Delete):
        target_table = stmt.table
        if "workspace_id" in target_table.c:
            orm_execute_state.statement = stmt.where(target_table.c.workspace_id == wid)
        elif target_table.name == Workspace.__tablename__:
            orm_execute_state.statement = stmt.where(target_table.c.id == wid)
        else:
            raise TenantIsolationError(
                f"Table {target_table.name!r} is not tenant-scoped for WorkspaceScopedSession."
            )
        return None

    if isinstance(stmt, Insert):
        raise TenantIsolationError(
            "Direct Core INSERT statements are prohibited on WorkspaceScopedSession; "
            "add ORM model instances instead."
        )

    raise TenantIsolationError(
        f"Unsupported statement type {type(stmt).__name__} on WorkspaceScopedSession."
    )


def _validate_workspace_ownership_in_flush(session: WorkspaceScopedSession) -> None:
    wid = session.workspace_id

    for obj in session.new:
        if isinstance(obj, TenantScopedMixin):
            if obj.workspace_id is None:
                obj.workspace_id = wid
            elif obj.workspace_id != wid:
                raise TenantIsolationError(
                    f"Cannot insert {type(obj).__name__} for foreign workspace "
                    f"{obj.workspace_id!r} inside session for workspace {wid!r}."
                )
        elif isinstance(obj, Workspace):
            if obj.id != wid:
                raise TenantIsolationError(
                    f"Cannot insert Workspace {obj.id!r} inside session for workspace {wid!r}."
                )

    for obj in session.dirty:
        if isinstance(obj, TenantScopedMixin):
            if obj.workspace_id != wid:
                raise TenantIsolationError(
                    f"Cannot modify {type(obj).__name__} for foreign workspace "
                    f"{obj.workspace_id!r} inside session for workspace {wid!r}."
                )
            history = inspect(obj).attrs.workspace_id.history
            for prev_wid in history.deleted:
                if prev_wid is not None and prev_wid != wid:
                    raise TenantIsolationError(
                        f"Cannot reassign {type(obj).__name__} from workspace "
                        f"{prev_wid!r} to {wid!r}."
                    )
        elif isinstance(obj, Workspace):
            if obj.id != wid:
                raise TenantIsolationError(
                    f"Cannot modify Workspace {obj.id!r} inside session for workspace {wid!r}."
                )

    for obj in session.deleted:
        if isinstance(obj, TenantScopedMixin):
            if obj.workspace_id != wid:
                raise TenantIsolationError(
                    f"Cannot delete {type(obj).__name__} for foreign workspace "
                    f"{obj.workspace_id!r} inside session for workspace {wid!r}."
                )
            history = inspect(obj).attrs.workspace_id.history
            for prev_wid in history.deleted:
                if prev_wid is not None and prev_wid != wid:
                    raise TenantIsolationError(
                        f"Cannot delete {type(obj).__name__} originally belonging to workspace "
                        f"{prev_wid!r} inside session for workspace {wid!r}."
                    )
        elif isinstance(obj, Workspace):
            if obj.id != wid:
                raise TenantIsolationError(
                    f"Cannot delete Workspace {obj.id!r} inside session for workspace {wid!r}."
                )


@event.listens_for(WorkspaceScopedSession, "before_flush")
def _ws_before_flush(
    session: WorkspaceScopedSession,
    _flush_context: Any,
    _instances: Any,
) -> None:
    _validate_workspace_ownership_in_flush(session)
    _validate_target_matches_in_flush(session)


@event.listens_for(SystemSession, "before_flush")
def _sys_before_flush(
    session: SystemSession,
    _flush_context: Any,
    _instances: Any,
) -> None:
    _validate_target_matches_in_flush(session)


@event.listens_for(SystemSession, "do_orm_execute")
def _sys_do_orm_execute(orm_execute_state: ORMExecuteState) -> Any:
    session = orm_execute_state.session
    if not isinstance(session, SystemSession):
        return None
    stmt = orm_execute_state.statement
    if orm_execute_state.is_update and isinstance(stmt, Update):
        if stmt.table.name in (CampaignItem.__tablename__, CardDraft.__tablename__):
            return _execute_and_verify_target_matches(orm_execute_state)
    return None


def open_workspace_session(
    engine: Engine,
    workspace_id: str,
    **session_kwargs: Any,
) -> WorkspaceScopedSession:
    """Open a ``WorkspaceScopedSession`` bound to ``workspace_id``."""
    return WorkspaceScopedSession(bind=engine, workspace_id=workspace_id, **session_kwargs)


def open_system_session(
    engine: Engine,
    *,
    reason: str,
    **session_kwargs: Any,
) -> SystemSession:
    """Open an explicit unscoped system session requiring a non-empty ``reason``."""
    return SystemSession(bind=engine, reason=reason, **session_kwargs)
