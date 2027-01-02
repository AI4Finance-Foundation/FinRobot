"""Streaming backfill, index plan, >999 ticker scope, and helper tests for SqliteArtifactStore."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio

from finrobot.artifact.sqlite_store import (
    _SUMMARY_COLUMNS,
    SqliteArtifactStore,
    _headline_from_summary,
    _strip_inline_markdown,
)
from tests.artifact.conftest import _make_artifact

UTC = timezone.utc


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[SqliteArtifactStore]:
    s = SqliteArtifactStore(db_path=tmp_path / "artifacts.db")
    try:
        yield s
    finally:
        await s.close()


@pytest.mark.asyncio
async def test_rebuild_summaries_rejects_non_positive_batch_size(
    store: SqliteArtifactStore,
) -> None:
    with pytest.raises(ValueError, match="batch_size must be >= 1"):
        await store.rebuild_summaries(batch_size=0)
    with pytest.raises(ValueError, match="batch_size must be >= 1"):
        await store.rebuild_summaries(batch_size=-5)


@pytest.mark.asyncio
async def test_rebuild_summaries_streams_sparse_and_negative_rowids(
    store: SqliteArtifactStore,
) -> None:
    """Keyset pagination over rowid must cover sparse gaps, negative rowids,
    and unparseable payloads across multiple commits without touching payloads."""
    now = datetime.now(tz=UTC)
    for i in range(9):
        art = _make_artifact(id=f"art_{i}", ticker=f"T{i}", created_at=now + timedelta(minutes=i))
        art.outputs.structured["thesis"] = {"recommendation": "BUY", "price_target": 100.0 + i}
        await store.save(art)

    # Create sparse rowids by deleting alternating rows, plus a negative rowid
    # and an unparseable row in the middle of the sequence.
    with sqlite3.connect(store._db_path) as conn:
        conn.execute("DELETE FROM artifacts WHERE id IN ('art_1', 'art_4', 'art_7')")
        conn.execute("UPDATE artifacts SET rowid = -10 WHERE id = 'art_0'")
        conn.execute(
            "INSERT INTO artifacts (rowid, id, ticker, type, created_at, payload) "
            "VALUES (5, 'art_corrupt', 'BAD', 'dcf', ?, 'not-json')",
            ((now + timedelta(minutes=20)).isoformat(),),
        )
        conn.execute("UPDATE artifacts SET verdict = NULL, target_price = NULL")
        conn.commit()
        payload_before = dict(conn.execute("SELECT id, payload FROM artifacts").fetchall())

    rebuilt = await store.rebuild_summaries(batch_size=2)
    assert rebuilt == 6  # 9 - 3 deleted = 6 valid rows; corrupt row skipped

    all_rows = await store.list_by_ticker(limit=20)
    corrupt_rows = [s for s in all_rows if s.id == "art_corrupt"]
    assert len(corrupt_rows) == 1
    assert corrupt_rows[0].verdict is None
    valid_rows = {s.id: s for s in all_rows if s.id != "art_corrupt"}
    assert set(valid_rows) == {"art_0", "art_2", "art_3", "art_5", "art_6", "art_8"}
    for i in (0, 2, 3, 5, 6, 8):
        assert valid_rows[f"art_{i}"].verdict == "BUY"
        assert valid_rows[f"art_{i}"].target_price == pytest.approx(100.0 + i)

    with sqlite3.connect(store._db_path) as conn:
        payload_after = dict(conn.execute("SELECT id, payload FROM artifacts").fetchall())
    assert payload_after == payload_before


@pytest.mark.asyncio
async def test_rebuild_summaries_uses_batched_executemany(store: SqliteArtifactStore) -> None:
    """rebuild_summaries must batch updates via executemany, not per-row execute."""
    for i in range(12):
        art = _make_artifact(id=f"art_{i}")
        art.outputs.structured["thesis"] = {"recommendation": "HOLD", "price_target": 50.0 + i}
        await store.save(art)

    conn = await store._conn_ready()
    executemany_calls = 0
    execute_updates = 0
    orig_executemany = conn.executemany
    orig_execute = conn.execute

    async def spy_executemany(sql: str, parameters: object) -> object:
        nonlocal executemany_calls
        if "UPDATE artifacts SET" in sql:
            executemany_calls += 1
        return await orig_executemany(sql, parameters)  # type: ignore[arg-type]

    def spy_execute(sql: str, parameters: object = None) -> object:
        nonlocal execute_updates
        if "UPDATE artifacts SET" in sql:
            execute_updates += 1
        return orig_execute(sql, parameters)  # type: ignore[arg-type]

    conn.executemany = spy_executemany  # type: ignore[method-assign]
    conn.execute = spy_execute  # type: ignore[method-assign]
    try:
        updated = await store.rebuild_summaries(batch_size=5)
    finally:
        conn.executemany = orig_executemany  # type: ignore[method-assign]
        conn.execute = orig_execute  # type: ignore[method-assign]

    assert updated == 12
    assert executemany_calls == 3  # 5 + 5 + 2
    assert execute_updates == 0


@pytest.mark.asyncio
async def test_list_by_ticker_and_count_handle_over_1200_tickers(
    store: SqliteArtifactStore,
) -> None:
    """Coverage sets exceeding SQLite's historical 999 variable cap must work
    for both list_by_ticker() and count() via single-parameter json_each(?)."""
    conn = await store._conn_ready()
    now = datetime.now(tz=UTC)
    tickers = [f"TKR{i:04d}" for i in range(1_250)]
    rows = []
    for i, tkr in enumerate(tickers):
        art = _make_artifact(id=f"art_{i:04d}", ticker=tkr, created_at=now + timedelta(seconds=i))
        art.outputs.structured["thesis"] = {"recommendation": "BUY", "price_target": 100.0 + i}
        rows.append(
            (
                art.id,
                tkr,
                "[]",
                "dcf",
                "BUY",
                art.meta.created_at.isoformat(),
                None,
                1 if i % 10 == 0 else 0,
                100.0,
                100.0 + i,
                None,
                "yfinance",
                f"Headline {tkr}",
                None,
                "yfinance",
                0,
                "{}",
            )
        )
    await conn.executemany(
        """
        INSERT INTO artifacts (
            id, ticker, cross_tickers, type, verdict, created_at,
            last_viewed_at, archived, entry_price, target_price,
            target_date, source, headline, tagline, primary_provider,
            fairly_valued, payload
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    await conn.commit()

    scope_all = {t.lower() for t in tickers}
    expected_active = sum(1 for i in range(1_250) if i % 10 != 0)
    assert await store.count(tickers=scope_all) == expected_active
    assert await store.count(tickers=scope_all, include_archived=True) == 1_250
    assert await store.count(tickers={"tkr0001"}) == 1
    assert await store.distinct_ticker_count() == expected_active

    page = await store.list_by_ticker(tickers=scope_all, limit=15)
    assert len(page) == 15
    # Newest active row comes first (descending created_at).
    assert page[0].id == "art_1249"
    single_page = await store.list_by_ticker(tickers={"tkr0001"}, limit=5)
    assert [s.id for s in single_page] == ["art_0001"]


@pytest.mark.asyncio
async def test_query_plans_use_composite_and_covering_indexes(
    store: SqliteArtifactStore,
) -> None:
    """Verify SQLite query plans avoid full scans and unnecessary temp B-trees."""
    await store.save(_make_artifact(id="art_a", ticker="AAPL"))
    await store.save(_make_artifact(id="art_m", ticker="MSFT"))

    with sqlite3.connect(store._db_path) as conn:
        single_plan = "\n".join(
            str(r)
            for r in conn.execute(
                f"EXPLAIN QUERY PLAN SELECT {_SUMMARY_COLUMNS} FROM artifacts "
                "WHERE ticker = ? AND archived = 0 ORDER BY created_at DESC LIMIT ?",
                ("AAPL", 100),
            ).fetchall()
        )
        assert "idx_artifacts_ticker_archived_created" in single_plan
        assert "USE TEMP B-TREE" not in single_plan

        count_multi_plan = "\n".join(
            str(r)
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM artifacts "
                "WHERE archived = 0 AND ticker IN (SELECT value FROM json_each(?))",
                ('["AAPL","MSFT"]',),
            ).fetchall()
        )
        assert "COVERING INDEX idx_artifacts_archived_ticker" in count_multi_plan
        assert "USE TEMP B-TREE" not in count_multi_plan

        distinct_plan = "\n".join(
            str(r)
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(DISTINCT ticker) FROM artifacts "
                "WHERE ticker IS NOT NULL AND archived = 0"
            ).fetchall()
        )
        assert "COVERING INDEX idx_artifacts_archived_ticker" in distinct_plan
        assert "USE TEMP B-TREE" not in distinct_plan

        keyset_plan = "\n".join(
            str(r)
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT rowid, id, payload FROM artifacts "
                "WHERE rowid > ? ORDER BY rowid ASC LIMIT ?",
                (0, 100),
            ).fetchall()
        )
        assert "INTEGER PRIMARY KEY" in keyset_plan
        assert "USE TEMP B-TREE" not in keyset_plan


@pytest.mark.asyncio
async def test_row_to_summary_cross_tickers_fresh_empty_lists(
    store: SqliteArtifactStore,
) -> None:
    """Skipping json.loads on '[]' must still return distinct empty lists per summary."""
    await store.save(_make_artifact(id="art_1", ticker="AAPL"))
    await store.save(_make_artifact(id="art_2", ticker="MSFT"))
    summaries = await store.list_by_ticker(limit=10)
    assert len(summaries) == 2
    assert summaries[0].cross_tickers == []
    summaries[0].cross_tickers.append("MUTATED")
    assert summaries[1].cross_tickers == []


def test_strip_inline_markdown_and_headline_fast_helpers() -> None:
    assert _strip_inline_markdown("> - **Bold** `code` text") == "Bold code text"
    assert _strip_inline_markdown("Plain text_with_underscores ~tilde~") == (
        "Plain text_with_underscores ~tilde~"
    )
    assert _headline_from_summary("# Title\n---\n* * *\n**Lead** `prose`") == "Lead prose"
