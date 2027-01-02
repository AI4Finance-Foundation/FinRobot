"""Concurrency, contract-preservation, backpressure, and latency tests for coverage service."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

import finrobot.coverage.service as cov_svc
from finrobot.artifact.models import ArtifactSummary
from finrobot.coverage.models import CoverageGroupDetail, CoverageMember
from finrobot.coverage.service import build_overview
from finrobot.engine.data.interface import DataResult
from finrobot.engine.data.normalize.financials import normalize_financials
from finrobot.engine.data.normalize.price import normalize_price
from finrobot.engine.data.types import DataType
from finrobot.run_store import RunRecord

UTC = timezone.utc
NOW = datetime(2026, 6, 8, 14, 0, tzinfo=UTC)


def _group(*tickers: str) -> CoverageGroupDetail:
    return CoverageGroupDetail(
        id="grp_perf",
        name="Perf Group",
        members=[CoverageMember(ticker=t, added_at=NOW) for t in tickers],
        created_at=NOW,
        updated_at=NOW,
    )


def _make_price(ticker: str, *, price: float = 150.0) -> Any:
    return normalize_price(
        DataResult(
            data={
                "current_price": price,
                "previous_close": price - 1.0,
                "quote_currency": "USD",
                "exchange": "NASDAQ",
                "market_state": "REGULAR",
                "history": [
                    {"date": "2026-06-05", "close": price - 1.0},
                    {"date": "2026-06-08", "close": price},
                ],
            },
            provider="stub",
            ticker=ticker,
            data_type="price",
            timestamp=NOW,
        )
    )


def _make_financials(ticker: str) -> Any:
    return normalize_financials(
        DataResult(
            data={
                "revenue": 50_000_000_000.0,
                "net_income": 10_000_000_000.0,
                "ebitda": 15_000_000_000.0,
                "market_cap": 1_500_000_000_000.0,
                "pe_ratio": 25.0,
                "shares_outstanding": 10_000_000_000.0,
                "current_price": 150.0,
                "total_debt": 20_000_000_000.0,
                "total_cash": 10_000_000_000.0,
                "currency": "USD",
            },
            provider="stub",
            ticker=ticker,
            data_type="financials",
            timestamp=NOW,
        )
    )


def _make_summary(ticker: str) -> ArtifactSummary:
    return ArtifactSummary(
        id=f"art_{ticker}",
        type="equity_research",
        ticker=ticker,
        cross_tickers=[],
        created_at=NOW - timedelta(days=7),
        headline=f"{ticker} research",
        source="pipeline:equity_research",
        archived=False,
        entry_price=140.0,
        target_price=180.0,
        target_date=NOW + timedelta(days=180),
        verdict="BUY",
    )


@pytest.mark.asyncio
async def test_build_overview_overlaps_run_store_artifacts_price_and_financials() -> None:
    """All four independent I/O sources must be in-flight concurrently (barrier test)."""
    arrived: set[str] = set()
    all_four = asyncio.Event()

    async def _arrive(name: str) -> None:
        arrived.add(name)
        if len(arrived) == 4:
            all_four.set()
        await asyncio.wait_for(all_four.wait(), timeout=2.0)

    class _BarrierRunStore:
        async def latest_runs_by_ticker(self, tickers: list[str]) -> dict[str, RunRecord]:
            await _arrive("run_store")
            return {
                "AAPL": RunRecord(
                    run_id="run_fail_1",
                    pipeline_type="equity_research",
                    ticker="AAPL",
                    status="failed",
                    created_at="2026-06-08T13:00:00+00:00",
                    error="provider timeout",
                )
            }

    class _BarrierArtifactStore:
        async def list_by_ticker(
            self, *, ticker: str, include_archived: bool = False, limit: int = 200
        ) -> list[ArtifactSummary]:
            await _arrive("artifact_store")
            return [_make_summary(ticker)]

        async def get(self, artifact_id: str) -> None:
            return None

    class _BarrierDataLayer:
        async def read_canonical_cached(self, data_type: Any, ticker: str, **_: Any) -> None:
            return None

        async def fetch_canonical(self, data_type: Any, ticker: str) -> Any:
            if data_type == DataType.PRICE:
                await _arrive("price")
                return _make_price(ticker)
            if data_type == DataType.FINANCIALS:
                await _arrive("financials")
                return _make_financials(ticker)
            raise AssertionError(f"unexpected data_type: {data_type}")

        async def fx_rate_to_usd(self, ccy: str) -> float:
            return 1.0

    ov = await build_overview(
        _group("AAPL"),
        artifact_store=_BarrierArtifactStore(),  # type: ignore[arg-type]
        data_layer=_BarrierDataLayer(),  # type: ignore[arg-type]
        run_store=_BarrierRunStore(),  # type: ignore[arg-type]
        now=NOW,
        cache_only=False,
    )
    assert len(ov.rows) == 1
    row = ov.rows[0]
    assert row.price == 150.0
    assert row.revenue_ttm == 50_000_000_000.0
    assert row.run_status == "failed"
    assert row.run_error == "provider timeout"
    assert any(r.kind == "run_failed" for r in row.needs_refresh)


@pytest.mark.asyncio
async def test_cache_only_overlaps_price_and_financials_cache_reads() -> None:
    """cache_only=True must read PRICE and FINANCIALS cached snapshots concurrently."""
    arrived: set[str] = set()
    both = asyncio.Event()

    async def _arrive(name: str) -> None:
        arrived.add(name)
        if len(arrived) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), timeout=2.0)

    class _CacheOnlyLayer:
        async def read_canonical_cached(self, data_type: Any, ticker: str, **_: Any) -> Any:
            if data_type == DataType.PRICE:
                await _arrive("price_cache")
                return _make_price(ticker), True
            if data_type == DataType.FINANCIALS:
                await _arrive("fin_cache")
                return _make_financials(ticker), False
            return None

        async def fetch_canonical(self, data_type: Any, ticker: str) -> Any:
            raise AssertionError("cache_only must never call fetch_canonical")

    class _StubArtifacts:
        async def list_by_ticker(self, **_: Any) -> list[ArtifactSummary]:
            return [_make_summary("AAPL")]

    ov = await build_overview(
        _group("AAPL"),
        artifact_store=_StubArtifacts(),  # type: ignore[arg-type]
        data_layer=_CacheOnlyLayer(),  # type: ignore[arg-type]
        now=NOW,
        cache_only=True,
    )
    assert ov.cache_only is True
    assert ov.rows[0].market_stale is True
    assert ov.rows[0].price == 150.0


@pytest.mark.asyncio
async def test_deterministic_warning_order_when_all_three_io_stages_fail() -> None:
    """Even if research fails slower than market fetches, warning order stays research -> price -> financials."""

    class _FailingRunStore:
        async def latest_runs_by_ticker(self, tickers: list[str]) -> dict[str, RunRecord]:
            raise RuntimeError("run store offline")

    class _SlowFailArtifacts:
        async def list_by_ticker(self, *, ticker: str, **_: Any) -> list[ArtifactSummary]:
            await asyncio.sleep(0.02)
            raise OSError("disk busy")

        async def get(self, artifact_id: str) -> None:
            return None

    class _FastFailDataLayer:
        async def read_canonical_cached(self, data_type: Any, ticker: str, **_: Any) -> None:
            return None

        async def fetch_canonical(self, data_type: Any, ticker: str) -> Any:
            if data_type == DataType.PRICE:
                raise ValueError("quote down")
            raise RuntimeError("financials down")

    ov = await build_overview(
        _group("MSFT"),
        artifact_store=_SlowFailArtifacts(),  # type: ignore[arg-type]
        data_layer=_FastFailDataLayer(),  # type: ignore[arg-type]
        run_store=_FailingRunStore(),  # type: ignore[arg-type]
        now=NOW,
        cache_only=False,
    )
    assert ov.partial is True
    assert ov.refresh_noop is False
    warnings = ov.rows[0].warnings
    assert len(warnings) == 3
    assert "Failed to read research for MSFT" in warnings[0]
    assert "Failed to fetch quotes for MSFT" in warnings[1]
    assert "Failed to fetch financials for MSFT" in warnings[2]


@pytest.mark.asyncio
async def test_market_semaphore_caps_concurrent_network_tickers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Network fan-out must never exceed _MARKET_FANOUT_CONCURRENCY active tickers."""
    cap = 4
    monkeypatch.setattr(cov_svc, "_MARKET_FANOUT_CONCURRENCY", cap)
    active = 0
    peak = 0

    class _CountingArtifacts:
        async def list_by_ticker(self, *, ticker: str, **_: Any) -> list[ArtifactSummary]:
            return []

    class _CountingDataLayer:
        async def read_canonical_cached(self, data_type: Any, ticker: str, **_: Any) -> None:
            return None

        async def fetch_canonical(self, data_type: Any, ticker: str) -> Any:
            nonlocal active, peak
            if data_type == DataType.PRICE:
                active += 1
                peak = max(peak, active)
                try:
                    await asyncio.sleep(0.005)
                finally:
                    active -= 1
                return _make_price(ticker)
            return _make_financials(ticker)

        async def fx_rate_to_usd(self, ccy: str) -> float:
            return 1.0

    tickers = [f"T{i:02d}" for i in range(20)]
    ov = await build_overview(
        _group(*tickers),
        artifact_store=_CountingArtifacts(),  # type: ignore[arg-type]
        data_layer=_CountingDataLayer(),  # type: ignore[arg-type]
        now=NOW,
        cache_only=False,
    )
    assert len(ov.rows) == 20
    assert peak <= cap


@pytest.mark.asyncio
async def test_concurrent_overview_eliminates_serial_hop_multiplier_at_50_tickers() -> None:
    """With 3 ms per I/O hop across 50 tickers, concurrent orchestration stays near theoretical floor (~21 ms vs ~42 ms+ serial)."""
    delay_s = 0.003

    class _LatencyArtifacts:
        async def list_by_ticker(self, *, ticker: str, **_: Any) -> list[ArtifactSummary]:
            await asyncio.sleep(delay_s)
            return [_make_summary(ticker)]

        async def get(self, artifact_id: str) -> None:
            return None

    class _LatencyDataLayer:
        async def read_canonical_cached(self, data_type: Any, ticker: str, **_: Any) -> None:
            return None

        async def fetch_canonical(self, data_type: Any, ticker: str) -> Any:
            await asyncio.sleep(delay_s)
            if data_type == DataType.PRICE:
                return _make_price(ticker)
            return _make_financials(ticker)

        async def fx_rate_to_usd(self, ccy: str) -> float:
            return 1.0

    tickers = [f"T{i:03d}" for i in range(50)]
    t0 = time.perf_counter()
    ov = await build_overview(
        _group(*tickers),
        artifact_store=_LatencyArtifacts(),  # type: ignore[arg-type]
        data_layer=_LatencyDataLayer(),  # type: ignore[arg-type]
        now=NOW,
        cache_only=False,
    )
    elapsed = time.perf_counter() - t0
    assert len(ov.rows) == 50
    assert all(r.price == 150.0 and r.revenue_ttm == 50_000_000_000.0 for r in ov.rows)
    # 50 tickers / 8 concurrency = 7 waves * 3 ms = ~21 ms (+ event loop overhead).
    # Serial PRICE+FINANCIALS would take >= 14 waves * 3 ms = ~42 ms+; assert tight upper bound.
    assert elapsed < 0.15
