"""Workspace-scoped blob storage adapters and commit-safe orphan-blob cleanup hooks.

Defines the ``MediaStoreAdapter`` abstract interface (shared across local disk
storage and future S3-compatible hosted storage), ``LocalMediaStoreAdapter``
with strict workspace/key confinement and atomic ``0600`` ``.eml`` writes, and
``attach_blob_cleanup_hooks`` to queue blob deletions during ``media_assets``
and ``sent_messages`` deletes and execute them only after ``after_commit``.
"""

from __future__ import annotations

import os
import re
import secrets
import stat
import sys
from abc import ABC, abstractmethod
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from sqlalchemy import event, select
from sqlalchemy.orm import ORMExecuteState, Session

from .db_session import WorkspaceScopedSession
from .models import MediaAsset, SentMessage

WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_QUEUE_INFO_KEY = "_perennote_pending_blob_deletes"


class MediaStoreError(Exception):
    """Base error for blob storage operations."""


class InvalidBlobPathError(MediaStoreError, ValueError):
    """Raised when a workspace_id, blob_key, or resolved filesystem path violates confinement."""


class BlobNotFoundError(MediaStoreError, FileNotFoundError):
    """Raised when a requested blob does not exist in the workspace store."""


def validate_workspace_id(workspace_id: str) -> str:
    """Validate and return a safe, single-segment workspace identifier."""
    if not isinstance(workspace_id, str):
        raise InvalidBlobPathError("workspace_id must be a string.")
    if not workspace_id or workspace_id != workspace_id.strip():
        raise InvalidBlobPathError("workspace_id must be a non-empty string without surrounding whitespace.")
    if "\x00" in workspace_id or "/" in workspace_id or "\\" in workspace_id:
        raise InvalidBlobPathError(f"Invalid workspace_id: {workspace_id!r}")
    if workspace_id in (".", "..") or ".." in workspace_id:
        raise InvalidBlobPathError(f"Invalid workspace_id: {workspace_id!r}")
    if not WORKSPACE_ID_RE.match(workspace_id):
        raise InvalidBlobPathError(f"Invalid workspace_id format: {workspace_id!r}")
    return workspace_id


def validate_blob_key(blob_key: str) -> str:
    """Validate and return a safe relative POSIX blob key with no traversal segments."""
    if not isinstance(blob_key, str):
        raise InvalidBlobPathError("blob_key must be a string.")
    if not blob_key or blob_key != blob_key.strip():
        raise InvalidBlobPathError("blob_key must be a non-empty string without surrounding whitespace.")
    if any(ch in blob_key for ch in ("\x00", "\\", "\r", "\n")):
        raise InvalidBlobPathError(f"Invalid characters in blob_key: {blob_key!r}")
    if blob_key.startswith("/") or os.path.isabs(blob_key) or PurePosixPath(blob_key).is_absolute():
        raise InvalidBlobPathError(f"Absolute blob_key is not allowed: {blob_key!r}")

    segments = blob_key.split("/")
    for seg in segments:
        if not seg or seg in (".", ".."):
            raise InvalidBlobPathError(f"Invalid path segment in blob_key: {blob_key!r}")
    return "/".join(segments)


class MediaStoreAdapter(ABC):
    """Abstract workspace-scoped blob storage contract for media assets and .eml archives."""

    @abstractmethod
    def put_blob(
        self,
        workspace_id: str,
        blob_key: str,
        data: bytes,
        *,
        content_type: str | None = None,
        overwrite: bool = True,
    ) -> str:
        """Persist ``data`` under ``(workspace_id, blob_key)`` and return the normalized blob key."""

    @abstractmethod
    def get_blob(self, workspace_id: str, blob_key: str) -> bytes:
        """Read and return raw bytes for ``(workspace_id, blob_key)``."""

    @abstractmethod
    def delete_blob(self, workspace_id: str, blob_key: str) -> bool:
        """Delete ``(workspace_id, blob_key)`` idempotently; return True if removed, False if absent."""

    @abstractmethod
    def exists(self, workspace_id: str, blob_key: str) -> bool:
        """Return True if ``(workspace_id, blob_key)`` exists as a regular blob."""


class LocalMediaStoreAdapter(MediaStoreAdapter):
    """Filesystem-backed workspace-scoped blob store with 0700 roots and atomic 0600 .eml writes."""

    def __init__(
        self,
        root_dir: Path | str,
        *,
        default_file_mode: int = 0o600,
        eml_file_mode: int = 0o600,
        dir_mode: int = 0o700,
    ) -> None:
        self.root_dir: Path = Path(root_dir).expanduser().resolve()
        self.default_file_mode: int = default_file_mode & 0o777
        self.eml_file_mode: int = eml_file_mode & 0o600
        self.dir_mode: int = dir_mode & 0o777

    def _file_mode_for(self, blob_key: str) -> int:
        if blob_key.lower().endswith(".eml"):
            return 0o600
        return self.default_file_mode

    def _workspace_root(self, workspace_id: str) -> Path:
        valid_wid = validate_workspace_id(workspace_id)
        ws_root = self.root_dir / valid_wid
        if ws_root.is_symlink():
            raise InvalidBlobPathError(f"Workspace root may not be a symlink: {valid_wid!r}")
        real_root = Path(os.path.realpath(self.root_dir))
        real_ws = Path(os.path.realpath(ws_root))
        try:
            rel = real_ws.relative_to(real_root)
        except ValueError as exc:
            raise InvalidBlobPathError(
                f"Workspace root escapes store directory: {valid_wid!r}"
            ) from exc
        if rel.parts != (valid_wid,):
            raise InvalidBlobPathError(f"Workspace root resolved unexpectedly: {valid_wid!r}")
        return ws_root

    def resolve_path(self, workspace_id: str, blob_key: str) -> Path:
        """Validate and resolve a confined filesystem path without following symlinks outside root."""
        valid_wid = validate_workspace_id(workspace_id)
        valid_key = validate_blob_key(blob_key)
        ws_root = self._workspace_root(valid_wid)

        current = ws_root
        for segment in valid_key.split("/"):
            current = current / segment
            if current.is_symlink():
                raise InvalidBlobPathError(
                    f"Symlink component rejected in blob path: {valid_key!r}"
                )

        real_ws = Path(os.path.realpath(ws_root))
        real_target = Path(os.path.realpath(current))
        try:
            rel = real_target.relative_to(real_ws)
        except ValueError as exc:
            raise InvalidBlobPathError(
                f"Resolved blob path escapes workspace root: {valid_key!r}"
            ) from exc
        if not rel.parts:
            raise InvalidBlobPathError(f"Blob path may not target workspace root: {valid_key!r}")
        return current

    def _ensure_parent_dirs(self, workspace_id: str, blob_key: str) -> Path:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        ws_root = self._workspace_root(workspace_id)
        if not ws_root.exists():
            ws_root.mkdir(mode=self.dir_mode, exist_ok=True)
        if os.name == "posix":
            os.chmod(ws_root, self.dir_mode)

        target = self.resolve_path(workspace_id, blob_key)
        current = ws_root
        for segment in validate_blob_key(blob_key).split("/")[:-1]:
            current = current / segment
            if current.is_symlink():
                raise InvalidBlobPathError(f"Symlink directory rejected: {blob_key!r}")
            if not current.exists():
                current.mkdir(mode=self.dir_mode, exist_ok=True)
                if os.name == "posix":
                    os.chmod(current, self.dir_mode)
            elif not current.is_dir():
                raise InvalidBlobPathError(
                    f"Parent path component is not a directory: {blob_key!r}"
                )
        # Re-verify confinement after creating intermediate directories.
        return self.resolve_path(workspace_id, blob_key)

    def put_blob(
        self,
        workspace_id: str,
        blob_key: str,
        data: bytes,
        *,
        content_type: str | None = None,
        overwrite: bool = True,
    ) -> str:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("Blob data must be bytes-like.")
        raw = bytes(data)
        valid_key = validate_blob_key(blob_key)
        target = self._ensure_parent_dirs(workspace_id, valid_key)
        if target.exists() and target.is_dir():
            raise InvalidBlobPathError(f"Blob target is a directory: {valid_key!r}")
        if not overwrite and target.exists():
            raise FileExistsError(f"Blob already exists: {valid_key!r}")

        mode = self._file_mode_for(valid_key)
        tmp_path = target.parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW

        fd = os.open(str(tmp_path), flags, mode)
        fd_owned = True
        try:
            if os.name == "posix":
                os.fchmod(fd, mode)
            fh = os.fdopen(fd, "wb")
            fd_owned = False
            with fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            if not overwrite and target.exists():
                raise FileExistsError(f"Blob already exists: {valid_key!r}")
            if target.is_symlink():
                raise InvalidBlobPathError(f"Symlink target rejected: {valid_key!r}")
            os.replace(str(tmp_path), str(target))
            if os.name == "posix":
                os.chmod(target, mode)
        except Exception:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        return valid_key

    def get_blob(self, workspace_id: str, blob_key: str) -> bytes:
        valid_key = validate_blob_key(blob_key)
        target = self.resolve_path(workspace_id, valid_key)
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(str(target), flags)
        except FileNotFoundError as exc:
            raise BlobNotFoundError(f"Blob not found: {valid_key!r}") from exc
        except OSError as exc:
            # ELOOP indicates a symlink was encountered with O_NOFOLLOW.
            if getattr(exc, "errno", None) == getattr(os, "ELOOP", 40):
                raise InvalidBlobPathError(f"Symlink blob rejected: {valid_key!r}") from exc
            raise
        fd_owned = True
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise InvalidBlobPathError(f"Blob target is not a regular file: {valid_key!r}")
            fh = os.fdopen(fd, "rb")
            fd_owned = False
            with fh:
                return fh.read()
        except Exception:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise

    def delete_blob(self, workspace_id: str, blob_key: str) -> bool:
        valid_key = validate_blob_key(blob_key)
        target = self.resolve_path(workspace_id, valid_key)
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(st.st_mode):
            raise InvalidBlobPathError(f"Symlink blob rejected: {valid_key!r}")
        if stat.S_ISDIR(st.st_mode):
            raise InvalidBlobPathError(f"Cannot delete directory as blob: {valid_key!r}")
        try:
            target.unlink()
            return True
        except FileNotFoundError:
            return False

    def exists(self, workspace_id: str, blob_key: str) -> bool:
        valid_key = validate_blob_key(blob_key)
        target = self.resolve_path(workspace_id, valid_key)
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(st.st_mode):
            raise InvalidBlobPathError(f"Symlink blob rejected: {valid_key!r}")
        return stat.S_ISREG(st.st_mode)


def _is_same_or_descendant_tx(candidate_tx: Any, ancestor_tx: Any) -> bool:
    """Return True if ``candidate_tx`` is ``ancestor_tx`` or nested inside it."""
    curr = candidate_tx
    while curr is not None:
        if curr is ancestor_tx:
            return True
        curr = getattr(curr, "parent", None)
    return False


def _queue_blob_delete(session: Session, workspace_id: str | None, blob_key: str | None) -> None:
    if not workspace_id or not blob_key:
        return
    clean_wid = str(workspace_id).strip()
    clean_key = str(blob_key).strip()
    if not clean_wid or not clean_key:
        return
    tx = session.get_nested_transaction() or session.get_transaction()
    queue: list[tuple[Any, str, str]] = session.info.setdefault(_QUEUE_INFO_KEY, [])
    queue.append((tx, clean_wid, clean_key))


def attach_blob_cleanup_hooks(
    target: Session | type[Session],
    media_store: MediaStoreAdapter,
    *,
    on_delete_error: Callable[[str, str, Exception], None] | None = None,
) -> Callable[[], None]:
    """Attach commit-safe orphan-blob deletion hooks to a SQLAlchemy session or Session class.

    Queues ``(workspace_id, blob_key)`` pairs when ``MediaAsset`` or ``SentMessage``
    rows are deleted, discards queued deletions if the transaction (or nested savepoint)
    rolls back, and calls ``media_store.delete_blob`` only inside ``after_commit``.
    Returns a zero-argument detach callback.
    """

    def _on_before_flush(session: Session, _flush_context: Any, _instances: Any) -> None:
        for obj in session.deleted:
            if isinstance(obj, MediaAsset):
                _queue_blob_delete(session, obj.workspace_id, obj.blob_key)
            elif isinstance(obj, SentMessage):
                _queue_blob_delete(session, obj.workspace_id, obj.eml_blob_key)

    def _on_do_orm_execute(orm_execute_state: ORMExecuteState) -> Any:
        if not orm_execute_state.is_delete:
            return None
        stmt = orm_execute_state.statement
        target_table = getattr(stmt, "table", None)
        if target_table is None:
            return None
        table_name = target_table.name
        if table_name not in (MediaAsset.__tablename__, SentMessage.__tablename__):
            return None

        session = orm_execute_state.session
        whereclause = getattr(stmt, "whereclause", None)
        if table_name == MediaAsset.__tablename__:
            sel = select(MediaAsset.workspace_id, MediaAsset.blob_key)
        else:
            sel = select(SentMessage.workspace_id, SentMessage.eml_blob_key)
        if whereclause is not None:
            sel = sel.where(whereclause)

        params = orm_execute_state.parameters
        with session.no_autoflush:
            if isinstance(params, (list, tuple)):
                rows: list[Any] = []
                for param_set in params:
                    rows.extend(session.execute(sel, param_set).all())
            elif params:
                rows = list(session.execute(sel, params).all())
            else:
                rows = list(session.execute(sel).all())
        for wid, key in rows:
            _queue_blob_delete(session, wid, key)
        return None

    def _on_after_soft_rollback(session: Session, previous_transaction: Any) -> None:
        queue: list[tuple[Any, str, str]] | None = session.info.get(_QUEUE_INFO_KEY)
        if not queue:
            return
        if previous_transaction is None or getattr(previous_transaction, "parent", None) is None:
            queue.clear()
            return
        remaining = [
            entry for entry in queue if not _is_same_or_descendant_tx(entry[0], previous_transaction)
        ]
        queue[:] = remaining

    def _on_after_rollback(session: Session) -> None:
        queue: list[tuple[Any, str, str]] | None = session.info.get(_QUEUE_INFO_KEY)
        if queue is not None:
            queue.clear()

    def _on_after_commit(session: Session) -> None:
        if session.in_nested_transaction():
            # Savepoint commit is not durable until the outermost transaction commits.
            return
        queue: list[tuple[Any, str, str]] = session.info.pop(_QUEUE_INFO_KEY, [])
        if not queue:
            return
        seen: set[tuple[str, str]] = set()
        for _tx, wid, key in queue:
            pair = (wid, key)
            if pair in seen:
                continue
            seen.add(pair)
            try:
                media_store.delete_blob(wid, key)
            except Exception as exc:
                if on_delete_error is not None:
                    on_delete_error(wid, key, exc)
                else:
                    sys.stderr.write(
                        f"[perennote] WARNING: failed to delete orphan blob {wid}/{key}: {exc}\n"
                    )

    event.listen(target, "before_flush", _on_before_flush)
    event.listen(target, "do_orm_execute", _on_do_orm_execute)
    event.listen(target, "after_soft_rollback", _on_after_soft_rollback)
    event.listen(target, "after_rollback", _on_after_rollback)
    event.listen(target, "after_commit", _on_after_commit)

    def _detach() -> None:
        for evt_name, fn in (
            ("before_flush", _on_before_flush),
            ("do_orm_execute", _on_do_orm_execute),
            ("after_soft_rollback", _on_after_soft_rollback),
            ("after_rollback", _on_after_rollback),
            ("after_commit", _on_after_commit),
        ):
            if event.contains(target, evt_name, fn):
                event.remove(target, evt_name, fn)

    return _detach
