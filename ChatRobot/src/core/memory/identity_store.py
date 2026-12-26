"""Explicit, auditable cross-platform identity links.

This repository is the only access path for ``identity_links``. It never
infers links from names or bare IDs, and it does not merge platform memories.
"""

from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from dataclasses import replace
from typing import SupportsInt, cast

from core.identifiers import UserId, normalize_user_id
from core.memory.database import BaseRepository, SQLiteDatabase
from core.memory.models import IdentityLink


class IdentityLinkError(ValueError):
    """Base error for invalid or conflicting identity link operations."""


class IdentityLinkConflictError(IdentityLinkError):
    """Raised when an active platform identity already has an owner."""


class IdentityLinkNotFoundError(IdentityLinkError):
    """Raised when a requested link does not exist or cannot be changed."""


def _normalize_platform(platform: str) -> str:
    cleaned = str(platform).strip().lower()
    if not cleaned or ":" in cleaned or any(char.isspace() for char in cleaned):
        raise IdentityLinkError("platform must be a non-empty normalized name")
    return cleaned


def _normalize_identity_id(identity_id: str) -> str:
    cleaned = str(identity_id).strip()
    if not cleaned.startswith("person:"):
        raise IdentityLinkError("identity_id must use the person:<uuid> format")
    raw_uuid = cleaned.removeprefix("person:")
    try:
        parsed = uuid.UUID(raw_uuid)
    except ValueError as exc:
        raise IdentityLinkError("identity_id must contain a valid UUID") from exc
    canonical = str(parsed)
    if raw_uuid.lower() != canonical:
        raise IdentityLinkError("identity_id UUID must use canonical hyphenated form")
    return f"person:{canonical}"


def _normalize_link_user_id(platform: str, user_id: str) -> UserId:
    cleaned = str(user_id).strip()
    normalized = normalize_user_id(cleaned, default_platform=platform)
    if not cleaned or cleaned != normalized:
        raise IdentityLinkError("user_id must be a normalized platform user key")
    if not normalized.startswith(f"{platform}:user:") or not normalized.removeprefix(
        f"{platform}:user:"
    ):
        raise IdentityLinkError("user_id prefix must match platform")
    return normalized


def _normalize_source(source: str) -> str:
    cleaned = str(source).strip()
    if not cleaned:
        raise IdentityLinkError("source is required for identity link auditability")
    return cleaned


class IdentityLinkRepository(BaseRepository):
    """Repository for explicit identity links with fail-closed conflicts."""

    def __init__(self, db: SQLiteDatabase | sqlite3.Connection) -> None:
        # Keep the public constructor compatible with the other memory
        # repositories while accepting a connection in focused tests.
        self._conn_direct: sqlite3.Connection | None = None
        self._lock_direct: threading.RLock | None = None
        if isinstance(db, sqlite3.Connection):
            self._conn_direct = db
            self._lock_direct = threading.RLock()
        else:
            super().__init__(db)

    @property
    def _identity_conn(self) -> sqlite3.Connection:
        if self._conn_direct is not None:
            return self._conn_direct
        return self._conn

    @property
    def _identity_lock(self) -> threading.RLock:
        if self._lock_direct is not None:
            return self._lock_direct
        return self._lock

    @staticmethod
    def _row_value(row: sqlite3.Row | tuple[object, ...], name: str, index: int) -> object:
        return row[name] if isinstance(row, sqlite3.Row) else row[index]

    @classmethod
    def _row_to_link(cls, row: sqlite3.Row | tuple[object, ...]) -> IdentityLink:
        def as_int(value: object) -> int:
            return int(cast(SupportsInt, value))

        return IdentityLink(
            link_id=as_int(cls._row_value(row, "link_id", 0)),
            identity_id=str(cls._row_value(row, "identity_id", 1)),
            platform=str(cls._row_value(row, "platform", 2)),
            user_id=str(cls._row_value(row, "user_id", 3)),
            verified=bool(cls._row_value(row, "verified", 4)),
            source=str(cls._row_value(row, "source", 5)),
            created_at=as_int(cls._row_value(row, "created_at", 6)),
            updated_at=as_int(cls._row_value(row, "updated_at", 7)),
            revoked_at=(
                as_int(value)
                if (value := cls._row_value(row, "revoked_at", 8)) is not None
                else None
            ),
        )

    def create_link(
        self,
        *,
        identity_id: str,
        platform: str,
        user_id: str,
        source: str,
        verified: bool = False,
        now_ts: int | None = None,
    ) -> IdentityLink:
        normalized_identity = _normalize_identity_id(identity_id)
        normalized_platform = _normalize_platform(platform)
        normalized_user = _normalize_link_user_id(normalized_platform, user_id)
        normalized_source = _normalize_source(source)
        if not isinstance(verified, bool):
            raise IdentityLinkError("verified must be a boolean")
        now = int(time.time() if now_ts is None else now_ts)
        with self._identity_lock, self._identity_conn:
            existing = self._identity_conn.execute(
                """
                SELECT * FROM identity_links
                WHERE platform = ? AND user_id = ? AND revoked_at IS NULL
                """,
                (normalized_platform, normalized_user),
            ).fetchone()
            if existing is not None:
                raise IdentityLinkConflictError("active platform identity already has a link")
            try:
                cursor = self._identity_conn.execute(
                    """
                    INSERT INTO identity_links (
                        identity_id, platform, user_id, verified, source,
                        created_at, updated_at, revoked_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        normalized_identity,
                        normalized_platform,
                        normalized_user,
                        int(verified),
                        normalized_source,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise IdentityLinkConflictError("active platform identity already has a link") from exc
            row = self._identity_conn.execute(
                "SELECT * FROM identity_links WHERE link_id = ?", (cursor.lastrowid,)
            ).fetchone()
            if row is None:
                raise IdentityLinkError("identity link insert did not return a row")
            return self._row_to_link(row)

    def _get_link(self, link_id: int) -> IdentityLink:
        row = self._identity_conn.execute(
            "SELECT * FROM identity_links WHERE link_id = ?", (int(link_id),)
        ).fetchone()
        if row is None:
            raise IdentityLinkNotFoundError(f"identity link {link_id} does not exist")
        return self._row_to_link(row)

    def verify_link(self, link_id: int, *, source: str, now_ts: int | None = None) -> IdentityLink:
        normalized_source = _normalize_source(source)
        now = int(time.time() if now_ts is None else now_ts)
        with self._identity_lock, self._identity_conn:
            link = self._get_link(link_id)
            if link.revoked_at is not None:
                raise IdentityLinkConflictError("a revoked identity link cannot be verified")
            self._identity_conn.execute(
                "UPDATE identity_links SET verified = 1, source = ?, updated_at = ? WHERE link_id = ?",
                (normalized_source, now, link.link_id),
            )
            return replace(link, verified=True, source=normalized_source, updated_at=now)

    def revoke_link(self, link_id: int, *, source: str, now_ts: int | None = None) -> IdentityLink:
        normalized_source = _normalize_source(source)
        now = int(time.time() if now_ts is None else now_ts)
        with self._identity_lock, self._identity_conn:
            link = self._get_link(link_id)
            if link.revoked_at is not None:
                raise IdentityLinkConflictError("identity link is already revoked")
            self._identity_conn.execute(
                """
                UPDATE identity_links
                SET revoked_at = ?, updated_at = ?, source = ?
                WHERE link_id = ?
                """,
                (now, now, normalized_source, link.link_id),
            )
            return replace(link, source=normalized_source, updated_at=now, revoked_at=now)

    def get_active_link(self, *, platform: str, user_id: str) -> IdentityLink | None:
        normalized_platform = _normalize_platform(platform)
        normalized_user = _normalize_link_user_id(normalized_platform, user_id)
        with self._identity_lock:
            row = self._identity_conn.execute(
                """
                SELECT * FROM identity_links
                WHERE platform = ? AND user_id = ? AND revoked_at IS NULL
                ORDER BY updated_at DESC, link_id DESC
                LIMIT 1
                """,
                (normalized_platform, normalized_user),
            ).fetchone()
        return self._row_to_link(row) if row is not None else None

    def list_links(self, identity_id: str, *, include_revoked: bool = False) -> list[IdentityLink]:
        normalized_identity = _normalize_identity_id(identity_id)
        predicate = "" if include_revoked else " AND revoked_at IS NULL"
        with self._identity_lock:
            rows = self._identity_conn.execute(
                f"""
                SELECT * FROM identity_links
                WHERE identity_id = ?{predicate}
                ORDER BY updated_at DESC, link_id DESC
                """,
                (normalized_identity,),
            ).fetchall()
        return [self._row_to_link(row) for row in rows]

    def find_conflicts(self, *, platform: str, user_id: str) -> list[IdentityLink]:
        normalized_platform = _normalize_platform(platform)
        normalized_user = _normalize_link_user_id(normalized_platform, user_id)
        with self._identity_lock:
            rows = self._identity_conn.execute(
                """
                SELECT * FROM identity_links
                WHERE platform = ? AND user_id = ?
                ORDER BY updated_at DESC, link_id DESC
                """,
                (normalized_platform, normalized_user),
            ).fetchall()
        return [self._row_to_link(row) for row in rows]
