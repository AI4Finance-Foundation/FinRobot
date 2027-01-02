"""Query-plan, concurrency, idempotency, and batch-scaling tests for CoverageStore."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from finrobot.coverage.sqlite_store import (
    _LIST_GROUPS,
    _SELECT_MEMBERS,
    _SELECT_SYSTEM_GROUP,
    CoverageStore,
)


@pytest.mark.asyncio
async def test_explain_query_plan_avoids_temp_btree_and_table_scan(tmp_path: Path) -> None:
    """Verify covering/composite indexes eliminate temp B-tree sorts on hot queries."""
    store = CoverageStore(tmp_path / "plan.db")
    try:
        conn = await store._conn_ready()

        async with conn.execute(f"EXPLAIN QUERY PLAN {_SELECT_MEMBERS}", ("cov_1",)) as cur:
            member_plan = " | ".join(str(r[3]) for r in await cur.fetchall())
        assert "idx_coverage_members_group_sort" in member_plan
        assert "TEMP B-TREE" not in member_plan

        async with conn.execute(f"EXPLAIN QUERY PLAN {_LIST_GROUPS}") as cur:
            groups_plan = " | ".join(str(r[3]) for r in await cur.fetchall())
        assert "idx_coverage_groups_created" in groups_plan
        assert "TEMP B-TREE" not in groups_plan

        async with conn.execute(f"EXPLAIN QUERY PLAN {_SELECT_SYSTEM_GROUP}") as cur:
            sys_plan = " | ".join(str(r[3]) for r in await cur.fetchall())
        assert "idx_coverage_one_system" in sys_plan
        assert "SCAN coverage_groups" not in sys_plan
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_get_or_create_system_group_hot_path_skips_commits_and_cold_race_safe(
    tmp_path: Path,
) -> None:
    """Cold concurrent callers create one row; subsequent hot calls issue zero commits."""
    store = CoverageStore(tmp_path / "sys_race.db")
    try:
        # Cold-start concurrent race: 16 simultaneous callers must converge on 1 group
        results = await asyncio.gather(
            *(store.get_or_create_system_group("Studied Tickers", "Auto") for _ in range(16))
        )
        ids = {g.id for g in results}
        assert len(ids) == 1
        assert await store.count_groups() == 1

        # Instrument connection commit to prove hot-path reads issue zero write commits
        conn = await store._conn_ready()
        commit_calls = 0
        orig_commit = conn.commit

        async def _counting_commit() -> None:
            nonlocal commit_calls
            commit_calls += 1
            await orig_commit()

        conn.commit = _counting_commit  # type: ignore[method-assign]
        try:
            for _ in range(10):
                detail = await store.get_or_create_system_group("Studied Tickers", "Auto")
                assert detail.id == next(iter(ids))
        finally:
            conn.commit = orig_commit  # type: ignore[method-assign]

        assert commit_calls == 0
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_add_members_dedup_empty_batch_idempotency_and_large_batch(tmp_path: Path) -> None:
    """Verify deduplication, empty-batch no-op, note preservation, and 1,000-ticker batching."""
    store = CoverageStore(tmp_path / "batch.db")
    try:
        assert await store.add_members("cov_missing", ["AAPL"]) is None

        group = await store.get_or_create_system_group("Studied Tickers")
        original_updated = group.updated_at

        # Whitespace / empty tickers are a no-op and do not bump updated_at
        same = await store.add_members(group.id, ["", "   "])
        assert same is not None
        assert same.members == []
        assert same.updated_at == original_updated

        # Order-preserving deduplication and case/whitespace normalization
        d1 = await store.add_members(
            group.id, ["nvda", " NVDA ", "amd", "", "   ", "msft"], note="initial"
        )
        assert d1 is not None
        assert {m.ticker for m in d1.members} == {"AMD", "MSFT", "NVDA"}
        assert all(m.note == "initial" for m in d1.members)

        # Re-adding an existing ticker preserves its original added_at and note
        orig_nvda = next(m for m in d1.members if m.ticker == "NVDA")
        d2 = await store.add_members(group.id, ["NVDA", "TSM"], note="second")
        assert d2 is not None
        updated_nvda = next(m for m in d2.members if m.ticker == "NVDA")
        added_tsm = next(m for m in d2.members if m.ticker == "TSM")
        assert updated_nvda.added_at == orig_nvda.added_at
        assert updated_nvda.note == "initial"
        assert added_tsm.note == "second"

        # Large batch: 1,000 tickers inserted cleanly via executemany (4 existing + 1,000 new)
        batch = [f"TK{i:04d}" for i in range(1000)]
        t0 = time.perf_counter()
        d3 = await store.add_members(group.id, batch)
        elapsed_ms = (time.perf_counter() - t0) * 1e3
        assert d3 is not None
        assert len(d3.members) == 1004
        assert elapsed_ms < 500.0
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_concurrent_add_members_and_list_groups_summary_counts(tmp_path: Path) -> None:
    """Verify concurrent add_members calls serialize cleanly and list_groups counts match."""
    store = CoverageStore(tmp_path / "concurrent.db")
    try:
        sys_group = await store.get_or_create_system_group("Studied Tickers")

        # Insert 3 additional custom groups with earlier timestamps so chronological
        # ordering (created_at ASC) is exercised explicitly.
        conn = await store._conn_ready()
        for idx in range(3):
            ts = f"2025-01-0{idx + 1}T00:00:00+00:00"
            await conn.execute(
                "INSERT INTO coverage_groups (id, name, description, is_system, created_at, updated_at) "
                "VALUES (?, ?, NULL, 0, ?, ?)",
                (f"cov_custom_{idx}", f"Custom {idx}", ts, ts),
            )
        await conn.commit()

        # Fire 10 concurrent add_members batches against the same group
        batches = [[f"B{b}_{i:02d}" for i in range(10)] for b in range(10)]
        await asyncio.gather(*(store.add_members(sys_group.id, b) for b in batches))

        # Add a small known set to custom_1 (including an empty custom_0 and custom_2)
        d_custom = await store.add_members("cov_custom_1", ["AAPL", "GOOG"])
        assert d_custom is not None
        assert len(d_custom.members) == 2
        assert await store.add_members("cov_custom_0", ["ONLY"]) is not None

        summaries = await store.list_groups()
        by_id = {g.id: g for g in summaries}
        assert by_id["cov_custom_0"].member_count == 1
        assert by_id["cov_custom_1"].member_count == 2
        assert by_id["cov_custom_2"].member_count == 0
        assert by_id[sys_group.id].member_count == 100

        # Verify chronological ordering by created_at ASC (2025 custom groups precede 2026 system group)
        assert [g.id for g in summaries[:3]] == ["cov_custom_0", "cov_custom_1", "cov_custom_2"]
        assert summaries[-1].id == sys_group.id
    finally:
        await store.close()
