"""Regression, chunking, TTL preservation, and batching tests for QuoteCache."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from finrobot.engine.data import quote_cache as qc_mod
from finrobot.engine.data.quote_cache import (
    Quote,
    QuoteCache,
    QuoteFetchRateLimited,
)


@pytest.mark.asyncio
async def test_l2_to_l1_promotion_preserves_original_fetched_at_ttl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L2 promotion must preserve SQLite's ``fetched_at`` instead of resetting TTL.

    Regression: previously ``get_batch`` promoted fresh L2 hits with
    ``self._l1[ticker] = (price, now)``, granting an already-55s-old quote
    another full 60s in L1 (~2x TTL staleness).
    """
    db = tmp_path / "q.db"
    base_t = 1_700_000_000.0
    current_t = [base_t]
    monkeypatch.setattr(qc_mod.time, "time", lambda: current_t[0])

    # Seed L2 with a quote fetched at base_t (t=0).
    cache1 = QuoteCache(db_path=db, ttl_seconds=60.0)

    async def fetch1(missing: list[str]) -> dict[str, Quote | None]:
        return {t: Quote(price=150.0, currency="USD") for t in missing}

    await cache1.get_batch(["AAPL"], fetcher=fetch1)
    await cache1.close()

    # Advance to t=55s: row is still fresh in L2 (age 55s < 60s), cold in L1.
    cache2 = QuoteCache(db_path=db, ttl_seconds=60.0)
    current_t[0] = base_t + 55.0
    calls: list[str] = []

    async def fetch2(missing: list[str]) -> dict[str, Quote | None]:
        calls.extend(missing)
        return {t: Quote(price=160.0, currency="USD") for t in missing}

    hit = await cache2.get_batch(["AAPL"], fetcher=fetch2)
    assert hit == {"AAPL": Quote(price=150.0, currency="USD")}
    assert calls == []
    # L1 must carry the original L2 timestamp (base_t), not current_t[0].
    assert cache2._l1["AAPL"][1] == pytest.approx(base_t)

    # Advance to t=65s: only 10s since L1 promotion, but 65s since real fetch.
    # Must expire in L1+L2 and trigger a fresh fetch (no ~2x TTL staleness).
    current_t[0] = base_t + 65.0
    refreshed = await cache2.get_batch(["AAPL"], fetcher=fetch2)
    assert calls == ["AAPL"]
    assert refreshed == {"AAPL": Quote(price=160.0, currency="USD")}
    assert cache2._l1["AAPL"][1] == pytest.approx(base_t + 65.0)
    await cache2.close()


@pytest.mark.asyncio
async def test_duplicate_and_whitespace_tickers_deduplicated_in_order(tmp_path: Path) -> None:
    cache = QuoteCache(db_path=tmp_path / "q.db", ttl_seconds=60.0)
    fetched_batches: list[list[str]] = []

    async def fetcher(missing: list[str]) -> dict[str, Quote | None]:
        fetched_batches.append(list(missing))
        return {t: Quote(price=float(idx + 1), currency="USD") for idx, t in enumerate(missing)}

    raw = [" aapl ", "MSFT", "AAPL", "", "   ", "msft", "NVDA", "aapl"]
    out = await cache.get_batch(raw, fetcher=fetcher)
    assert fetched_batches == [["AAPL", "MSFT", "NVDA"]]
    assert list(out.keys()) == ["AAPL", "MSFT", "NVDA"]
    assert out == {
        "AAPL": Quote(price=1.0, currency="USD"),
        "MSFT": Quote(price=2.0, currency="USD"),
        "NVDA": Quote(price=3.0, currency="USD"),
    }

    # Clear L1 and verify peek_batch also handles duplicates cleanly.
    async with cache._l1_lock:
        cache._l1.clear()
    peeked = await cache.peek_batch(raw)
    assert list(peeked.keys()) == ["AAPL", "MSFT", "NVDA"]
    await cache.close()


@pytest.mark.asyncio
async def test_large_batch_over_sqlite_var_limit_never_drops_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batches exceeding 1,200 tickers (> legacy 999 SQLite variable cap) must
    execute cleanly across cold write, warm L2 read, peek_batch, and stale
    fallback without raising OperationalError or dropping the healthy connection."""
    n = 1_250
    tickers = [f"TKR{i:04d}" for i in range(n)]
    current_t = [1_700_000_000.0]
    monkeypatch.setattr(qc_mod.time, "time", lambda: current_t[0])

    cache = QuoteCache(
        db_path=tmp_path / "q.db", ttl_seconds=60.0, rate_limit_cooldown_seconds=30.0
    )

    async def initial_fetch(missing: list[str]) -> dict[str, Quote | None]:
        return {t: Quote(price=100.0 + i * 0.01, currency="USD") for i, t in enumerate(missing)}

    # 1. Cold miss + batched executemany L2 write.
    cold = await cache.get_batch(tickers, fetcher=initial_fetch)
    assert len(cold) == n
    assert cold[tickers[0]] == Quote(price=100.0, currency="USD")
    assert cold[tickers[-1]] == Quote(price=100.0 + (n - 1) * 0.01, currency="USD")

    conn_after_write = cache._conn
    assert conn_after_write is not None

    # Verify all rows actually persisted in SQLite.
    with sqlite3.connect(tmp_path / "q.db") as raw_conn:
        (row_count,) = raw_conn.execute("SELECT COUNT(*) FROM quotes_cache_v2").fetchone()
    assert row_count == n

    # Advance past TTL so stale-fallback path is exercised for all 1,250 tickers.
    current_t[0] += 120.0

    # 2. Rate-limited get_batch triggers _fill_from_stale across 3 chunks (>999).
    async def throttled(missing: list[str]) -> dict[str, Quote | None]:
        raise QuoteFetchRateLimited("429")

    stale = await cache.get_batch(tickers, fetcher=throttled)
    assert len(stale) == n
    assert stale[tickers[0]] == Quote(price=100.0, currency="USD")
    assert stale[tickers[-1]] == Quote(price=100.0 + (n - 1) * 0.01, currency="USD")
    assert cache._conn is conn_after_write, (
        "healthy connection must not be dropped on chunked stale read"
    )

    # Rewind clock back within TTL on the same db to test warm L2 read & peek_batch > 999.
    await cache.close()
    current_t[0] -= 120.0
    warm_cache = QuoteCache(db_path=tmp_path / "q.db", ttl_seconds=60.0)
    fetch_calls = 0

    async def unexpected_fetch(missing: list[str]) -> dict[str, Quote | None]:
        nonlocal fetch_calls
        fetch_calls += len(missing)
        return {t: Quote(price=999.0, currency="USD") for t in missing}

    # 3. peek_batch across 1,250 tickers.
    peeked = await warm_cache.peek_batch(tickers)
    assert len(peeked) == n
    assert peeked[tickers[0]] == Quote(price=100.0, currency="USD")
    assert peeked[tickers[-1]] == Quote(price=100.0 + (n - 1) * 0.01, currency="USD")
    warm_conn = warm_cache._conn
    assert warm_conn is not None

    # 4. Warm get_batch L2 read across 1,250 tickers (L1 cold -> L2 chunked SELECT -> L1 promote).
    warm_out = await warm_cache.get_batch(tickers, fetcher=unexpected_fetch)
    assert fetch_calls == 0
    assert len(warm_out) == n
    assert warm_cache._conn is warm_conn, (
        "healthy connection must not be dropped on chunked L2 read"
    )
    assert len(warm_cache._l1) == n
    await warm_cache.close()


@pytest.mark.asyncio
async def test_l2_write_uses_executemany_not_per_row_execute(tmp_path: Path) -> None:
    """L2 upsert must execute via a single batched ``executemany`` call."""
    cache = QuoteCache(db_path=tmp_path / "q.db", ttl_seconds=60.0)
    conn = await cache._conn_ready()

    executemany_calls = 0
    execute_upsert_calls = 0
    orig_executemany = conn.executemany
    orig_execute = conn.execute

    async def spy_executemany(sql: str, parameters: object) -> object:
        nonlocal executemany_calls
        if "INSERT INTO" in sql:
            executemany_calls += 1
        return await orig_executemany(sql, parameters)  # type: ignore[arg-type]

    def spy_execute(sql: str, parameters: object = None) -> object:
        nonlocal execute_upsert_calls
        if "INSERT INTO" in sql:
            execute_upsert_calls += 1
        return orig_execute(sql, parameters)  # type: ignore[arg-type]

    conn.executemany = spy_executemany  # type: ignore[method-assign]
    conn.execute = spy_execute  # type: ignore[method-assign]

    async def fetcher(missing: list[str]) -> dict[str, Quote | None]:
        return {t: Quote(price=50.0, currency="USD") for t in missing}

    try:
        batch = [f"B{i:03d}" for i in range(100)]
        out = await cache.get_batch(batch, fetcher=fetcher)
    finally:
        conn.executemany = orig_executemany  # type: ignore[method-assign]
        conn.execute = orig_execute  # type: ignore[method-assign]
        await cache.close()

    assert len(out) == 100
    assert executemany_calls == 1
    assert execute_upsert_calls == 0


@pytest.mark.asyncio
async def test_l1_expired_entries_swept_above_threshold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired L1 entries are reclaimed once L1 grows past the sweep threshold."""
    base_t = 1_700_000_000.0
    current_t = [base_t]
    monkeypatch.setattr(qc_mod.time, "time", lambda: current_t[0])
    monkeypatch.setattr(qc_mod, "_L1_SWEEP_THRESHOLD", 10)

    cache = QuoteCache(db_path=tmp_path / "q.db", ttl_seconds=60.0)

    async def fetcher(missing: list[str]) -> dict[str, Quote | None]:
        return {t: Quote(price=10.0) for t in missing}

    old_batch = [f"OLD{i:02d}" for i in range(12)]
    await cache.get_batch(old_batch, fetcher=fetcher)
    assert len(cache._l1) == 12

    # Expire all 12 entries and fetch one new ticker -> sweep drops the 12 expired ones.
    current_t[0] = base_t + 120.0
    await cache.get_batch(["FRESH"], fetcher=fetcher)
    assert list(cache._l1.keys()) == ["FRESH"]
    await cache.close()
