"""SQLite-backed CoverageStore — persistence for coverage groups + members.

Single db at ``~/.finrobot/coverage.db`` (own slot per the per-module
convention). Pure persistence: this layer depends only on
:mod:`finrobot.coverage.models` and :mod:`finrobot.paths` — it never imports
``engine`` or ``routes``. All orchestration (assembling the Coverage Table by
fetching prices / financials / artifacts) lives in :mod:`coverage.service`,
which sits above this store in the dependency graph (ADR-0012).

Concurrency model is copied verbatim from :class:`finrobot.run_store.RunStore`
and :class:`finrobot.artifact.sqlite_store.SqliteArtifactStore`: one lazily
opened aiosqlite connection guarded by an ``asyncio.Lock``, WAL +
``synchronous=NORMAL``, idempotent ``CREATE TABLE IF NOT EXISTS``.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from finrobot import paths as _paths
from finrobot.coverage.models import (
    CoverageGroupDetail,
    CoverageGroupSummary,
    CoverageMember,
)

logger = logging.getLogger(__name__)

_CREATE_GROUPS = """
CREATE TABLE IF NOT EXISTS coverage_groups (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    description TEXT,
    is_system   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
)
"""

_CREATE_MEMBERS = """
CREATE TABLE IF NOT EXISTS coverage_members (
    group_id TEXT NOT NULL,
    ticker   TEXT NOT NULL,
    added_at TEXT NOT NULL,
    note     TEXT,
    priority INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, ticker)
)
"""

_CREATE_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_coverage_members_group ON coverage_members(group_id)",
    # Composite index matching list_members() sort order eliminates temp B-tree sorting.
    "CREATE INDEX IF NOT EXISTS idx_coverage_members_group_sort "
    "ON coverage_members(group_id, priority DESC, added_at ASC)",
    "CREATE INDEX IF NOT EXISTS idx_coverage_groups_created ON coverage_groups(created_at)",
    # There is only ever ONE machine-seeded "Studied Tickers" group (see
    # get_system_group). A partial unique index makes that invariant a DB-level
    # guarantee: two concurrent cold-start find-or-creates can no longer both
    # INSERT an is_system=1 row and leave a ticker permanently orphaned in the
    # losing duplicate (BUG-088). SQLite supports partial indexes; this also
    # protects against multi-process writers, which an asyncio.Lock cannot.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_coverage_one_system "
    "ON coverage_groups(is_system) WHERE is_system = 1",
]

_SELECT_SYSTEM_GROUP = (
    "SELECT id, name, description, is_system, created_at, updated_at "
    "FROM coverage_groups WHERE is_system = 1 ORDER BY created_at ASC LIMIT 1"
)
_SELECT_GROUP_BY_ID = (
    "SELECT id, name, description, is_system, created_at, updated_at "
    "FROM coverage_groups WHERE id = ?"
)
_SELECT_MEMBERS = (
    "SELECT ticker, added_at, note, priority "
    "FROM coverage_members WHERE group_id = ? "
    "ORDER BY priority DESC, added_at ASC"
)
_INSERT_SYSTEM_GROUP = (
    "INSERT INTO coverage_groups "
    "(id, name, description, is_system, created_at, updated_at) "
    "VALUES (?, ?, ?, 1, ?, ?) "
    "ON CONFLICT DO NOTHING"
)
_INSERT_MEMBER = (
    "INSERT INTO coverage_members (group_id, ticker, added_at, note, priority) "
    "VALUES (?, ?, ?, ?, 0) "
    "ON CONFLICT(group_id, ticker) DO NOTHING"
)
_LIST_GROUPS = """
SELECT g.id, g.name, g.description, g.is_system, g.created_at, g.updated_at,
       (SELECT COUNT(*) FROM coverage_members m WHERE m.group_id = g.id) AS member_count
FROM coverage_groups g
ORDER BY g.created_at ASC
"""


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _row_to_group_summary(row: Sequence[Any]) -> CoverageGroupSummary:
    id_, name, description, is_system, created_at, updated_at, member_count = row
    return CoverageGroupSummary(
        id=id_,
        name=name,
        description=description,
        is_system=bool(is_system),
        created_at=_parse_dt(created_at),
        updated_at=_parse_dt(updated_at),
        member_count=int(member_count),
    )


def _row_to_group_detail(row: Sequence[Any], members: list[CoverageMember]) -> CoverageGroupDetail:
    id_, name, description, is_system, created_at, updated_at = row
    return CoverageGroupDetail(
        id=id_,
        name=name,
        description=description,
        is_system=bool(is_system),
        created_at=_parse_dt(created_at),
        updated_at=_parse_dt(updated_at),
        members=members,
    )


def _row_to_member(row: Sequence[Any]) -> CoverageMember:
    ticker, added_at, note, priority = row
    return CoverageMember(
        ticker=ticker,
        added_at=_parse_dt(added_at),
        note=note,
        priority=priority,
    )


class CoverageStore:
    """SQLite-backed store for coverage groups and their members."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            _paths.ensure_home()
            db_path = _paths.COVERAGE_DB
        self._db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._conn_lock = asyncio.Lock()

    async def _conn_ready(self) -> aiosqlite.Connection:
        if self._conn is not None:
            return self._conn
        async with self._conn_lock:
            if self._conn is None:
                Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
                conn = await aiosqlite.connect(self._db_path)
                try:
                    await _paths.configure_connection(conn)
                    await conn.execute(_CREATE_GROUPS)
                    await conn.execute(_CREATE_MEMBERS)
                    for stmt in _CREATE_INDEXES:
                        await conn.execute(stmt)
                    await conn.commit()
                except BaseException:
                    await conn.close()
                    raise
                self._conn = conn
        return self._conn

    # ── Groups ───────────────────────────────────────────────────────────────

    async def _fetch_members(
        self, conn: aiosqlite.Connection, group_id: str
    ) -> list[CoverageMember]:
        async with conn.execute(_SELECT_MEMBERS, (group_id,)) as cur:
            rows = await cur.fetchall()
        return [_row_to_member(r) for r in rows]

    async def get_or_create_system_group(
        self,
        name: str,
        description: str | None = None,
    ) -> CoverageGroupDetail:
        """Atomically find-or-create the single ``is_system`` ``Studied Tickers`` group.

        Two concurrent cold-start callers (first-screen ``list_groups`` +
        opening ``/stocks/:ticker``) used to each ``get → None → create`` and
        leave two duplicate system groups, orphaning whichever ticker landed in
        the losing row (BUG-088). The ``idx_coverage_one_system`` partial unique
        index makes a second ``is_system=1`` INSERT a no-op via
        ``ON CONFLICT DO NOTHING``; the subsequent read always resolves to the
        one surviving row, so the loser simply re-targets it. On the common hot
        path where the system group already exists, a read-before-write check
        under the connection lock avoids acquiring a SQLite write transaction or
        issuing a redundant commit.
        """
        conn = await self._conn_ready()
        async with self._conn_lock:
            async with conn.execute(_SELECT_SYSTEM_GROUP) as cur:
                row = await cur.fetchone()
            if row is None:
                group_id = f"cov_{uuid.uuid4().hex[:12]}"
                now = _iso(_now())
                await conn.execute(
                    _INSERT_SYSTEM_GROUP,
                    (group_id, name, description, now, now),
                )
                await conn.commit()
                async with conn.execute(_SELECT_SYSTEM_GROUP) as cur:
                    row = await cur.fetchone()
                assert row is not None
            group_id = str(row[0])
            members = await self._fetch_members(conn, group_id)
        return _row_to_group_detail(row, members)

    async def list_groups(self) -> list[CoverageGroupSummary]:
        conn = await self._conn_ready()
        async with conn.execute(_LIST_GROUPS) as cur:
            rows = await cur.fetchall()
        return [_row_to_group_summary(row) for row in rows]

    async def count_groups(self) -> int:
        conn = await self._conn_ready()
        async with conn.execute("SELECT COUNT(*) FROM coverage_groups") as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def get_system_group(self) -> CoverageGroupDetail | None:
        """The machine-seeded ``Studied Tickers`` group, or None if absent.

        Oldest system group wins (there is only ever one — the State-D seed and
        the search auto-add both target this single ``is_system=1`` row). Unlike
        :meth:`count_groups`-gated seeding, this lets the search-driven auto-add
        find the studied group even when the user already has hand-built groups.
        """
        conn = await self._conn_ready()
        async with conn.execute(_SELECT_SYSTEM_GROUP) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        members = await self._fetch_members(conn, str(row[0]))
        return _row_to_group_detail(row, members)

    async def get_group(self, group_id: str) -> CoverageGroupDetail | None:
        conn = await self._conn_ready()
        async with conn.execute(_SELECT_GROUP_BY_ID, (group_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        members = await self._fetch_members(conn, group_id)
        return _row_to_group_detail(row, members)

    # ── Members ────────────────────────────────────────────────────────────────

    async def list_members(self, group_id: str) -> list[CoverageMember]:
        conn = await self._conn_ready()
        return await self._fetch_members(conn, group_id)

    async def add_members(
        self,
        group_id: str,
        tickers: list[str],
        *,
        note: str | None = None,
    ) -> CoverageGroupDetail | None:
        """Add tickers to a group (idempotent). Returns the updated group, or
        ``None`` if the group doesn't exist. Re-adding an existing ticker is a
        no-op (keeps its original ``added_at``)."""
        conn = await self._conn_ready()
        clean = list(dict.fromkeys(t.strip().upper() for t in tickers if t and t.strip()))
        async with self._conn_lock:
            async with conn.execute(_SELECT_GROUP_BY_ID, (group_id,)) as cur:
                row = await cur.fetchone()
            if row is None:
                return None
            group_values = list(row)
            if clean:
                now = _iso(_now())
                await conn.executemany(
                    _INSERT_MEMBER,
                    ((group_id, ticker, now, note) for ticker in clean),
                )
                await conn.execute(
                    "UPDATE coverage_groups SET updated_at = ? WHERE id = ?",
                    (now, group_id),
                )
                await conn.commit()
                group_values[5] = now
            members = await self._fetch_members(conn, group_id)
        return _row_to_group_detail(group_values, members)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
