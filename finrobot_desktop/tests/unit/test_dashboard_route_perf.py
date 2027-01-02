"""Performance and concurrency regression tests for finrobot.routes.dashboard."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from finrobot.engine.data import quote_batch as quote_batch_mod
from finrobot.engine.data.quote_cache import Quote
from finrobot.routes import dashboard as dash_mod
from finrobot.routes.dashboard import (
    _signal_prices_usd,
    invalidate_dashboard_caches,
    recent_research,
)
from finrobot.artifact.models import ArtifactSummary

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)


def _quote(price: float | None, currency: str) -> Quote:
    return Quote(price=price, currency=currency)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_signal_prices_usd_deduplicates_and_resolves_all_currencies_concurrently() -> None:
    """Each unique foreign currency must be resolved exactly once, all in parallel."""
    started: list[str] = []
    in_flight = 0
    max_in_flight = 0
    release = asyncio.Event()

    async def _fx(ccy: str) -> float:
        nonlocal in_flight, max_in_flight
        started.append(ccy)
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        if len(started) == 4:
            release.set()
        await asyncio.wait_for(release.wait(), timeout=2.0)
        in_flight -= 1
        return {"TWD": 0.032, "HKD": 0.128, "JPY": 0.0067, "EUR": 1.09}[ccy]

    data_layer = SimpleNamespace(fx_rate_to_usd=_fx)
    quotes = {
        "AAPL": _quote(200.0, "USD"),
        "2330.TW": _quote(1000.0, "twd"),
        "2454.TW": _quote(1200.0, "TWD"),
        "0700.HK": _quote(400.0, "HKD"),
        "9988.HK": _quote(80.0, "hkd"),
        "7203.T": _quote(3000.0, "JPY"),
        "SAP.DE": _quote(180.0, "EUR"),
    }

    out = await _signal_prices_usd(quotes, data_layer)

    assert max_in_flight == 4
    assert len(started) == 4
    assert set(started) == {"TWD", "HKD", "JPY", "EUR"}
    assert out["AAPL"] == pytest.approx(200.0)
    assert out["2330.TW"] == pytest.approx(32.0)
    assert out["2454.TW"] == pytest.approx(38.4)
    assert out["0700.HK"] == pytest.approx(51.2)
    assert out["9988.HK"] == pytest.approx(10.24)
    assert out["7203.T"] == pytest.approx(20.1)
    assert out["SAP.DE"] == pytest.approx(196.2)


@pytest.mark.asyncio
async def test_signal_prices_usd_pure_usd_and_edge_cases_skip_fx_completely() -> None:
    """USD, non-positive, None, and unknown-currency quotes must never invoke FX lookup."""
    fx_calls = 0

    async def _fx(ccy: str) -> float:
        nonlocal fx_calls
        fx_calls += 1
        raise AssertionError(f"unexpected FX lookup for {ccy!r}")

    data_layer = SimpleNamespace(fx_rate_to_usd=_fx)
    quotes: dict[str, Quote | None] = {
        "AAPL": _quote(185.5, "usd"),
        "MSFT": _quote(420.0, "USD"),
        "ZERO": _quote(0.0, "TWD"),
        "NEG": _quote(-5.0, "HKD"),
        "NULL_PRICE": _quote(None, "EUR"),
        "MISSING": None,
        "UNKNOWN": _quote(50.0, ""),
    }

    out = await _signal_prices_usd(quotes, data_layer)

    assert fx_calls == 0
    assert out == {
        "AAPL": 185.5,
        "MSFT": 420.0,
        "ZERO": 0.0,
        "NEG": -5.0,
        "NULL_PRICE": None,
        "MISSING": None,
        "UNKNOWN": None,
    }


@pytest.mark.asyncio
async def test_signal_prices_usd_partial_currency_failure_only_degrades_failing_currencies() -> (
    None
):
    """A failing currency lookup must degrade only its own tickers while healthy currencies succeed."""
    from finrobot.engine.data.interface import ProviderError

    async def _fx(ccy: str) -> float:
        if ccy == "JPY":
            raise ProviderError("FX upstream unavailable")
        if ccy == "KRW":
            raise RuntimeError("sqlite worker wedged")
        return {"TWD": 0.032, "EUR": 1.1}[ccy]

    data_layer = SimpleNamespace(fx_rate_to_usd=_fx)
    quotes = {
        "2330.TW": _quote(1000.0, "TWD"),
        "7203.T": _quote(3000.0, "JPY"),
        "6758.T": _quote(15000.0, "JPY"),
        "005930.KS": _quote(70000.0, "KRW"),
        "SAP.DE": _quote(200.0, "EUR"),
        "AAPL": _quote(210.0, "USD"),
    }

    out = await _signal_prices_usd(quotes, data_layer)

    assert out["2330.TW"] == pytest.approx(32.0)
    assert out["7203.T"] is None
    assert out["6758.T"] is None
    assert out["005930.KS"] is None
    assert out["SAP.DE"] == pytest.approx(220.0)
    assert out["AAPL"] == pytest.approx(210.0)


@pytest.mark.asyncio
async def test_recent_research_overlaps_three_store_queries_and_preserves_unsorted_tie_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """recent_research must overlap list_by_ticker/count/distinct_ticker_count and rank accurately."""
    invalidate_dashboard_caches()
    arrived: set[str] = set()
    all_three = asyncio.Event()

    async def _arrive(name: str) -> None:
        arrived.add(name)
        if len(arrived) == 3:
            all_three.set()
        await asyncio.wait_for(all_three.wait(), timeout=2.0)

    # Deliberately UNSORTED summaries with empty-ticker entries and tied timestamps
    summaries = [
        ArtifactSummary(
            id="a_nvda_old",
            ticker="NVDA",
            cross_tickers=[],
            type="equity_research",
            created_at=NOW - timedelta(days=5),
            headline="NVDA old",
            source="pipeline",
            archived=False,
        ),
        ArtifactSummary(
            id="a_empty",
            ticker="",
            cross_tickers=[],
            type="equity_research",
            created_at=NOW,
            headline="No ticker",
            source="pipeline",
            archived=False,
        ),
        ArtifactSummary(
            id="a_msft_1",
            ticker="MSFT",
            cross_tickers=[],
            type="equity_research",
            created_at=NOW - timedelta(days=1),
            headline="MSFT 1",
            source="pipeline",
            archived=False,
        ),
        ArtifactSummary(
            id="a_aapl_1",
            ticker="AAPL",
            cross_tickers=[],
            type="equity_research",
            created_at=NOW - timedelta(days=1),
            headline="AAPL 1",
            source="pipeline",
            archived=False,
        ),
        ArtifactSummary(
            id="a_nvda_new",
            ticker="NVDA",
            cross_tickers=[],
            type="equity_research",
            created_at=NOW - timedelta(hours=1),
            headline="NVDA new",
            source="pipeline",
            archived=False,
        ),
        ArtifactSummary(
            id="a_msft_2",
            ticker="MSFT",
            cross_tickers=[],
            type="dcf",
            created_at=NOW - timedelta(days=2),
            headline="MSFT 2",
            source="pipeline",
            archived=False,
        ),
    ]

    class _BarrierStore:
        async def list_by_ticker(self, **_: Any) -> list[ArtifactSummary]:
            await _arrive("list")
            return list(summaries)

        async def count(self, **_: Any) -> int:
            await _arrive("count")
            return 600

        async def distinct_ticker_count(self, **_: Any) -> int:
            await _arrive("distinct")
            return 42

    async def _no_quotes(tickers: list[str]) -> dict[str, Quote | None]:
        return dict.fromkeys(tickers)

    monkeypatch.setattr(quote_batch_mod, "fetch_quotes_cache_only", _no_quotes)
    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                deps=SimpleNamespace(
                    artifact_store=_BarrierStore(),
                    data_layer=SimpleNamespace(),
                )
            )
        )
    )
    try:
        resp = await recent_research(req, limit=3, include_archived=False)  # type: ignore[arg-type]
        assert resp.total_in_store == 600
        assert resp.distinct_ticker_count == 42
        assert [item.ticker for item in resp.items] == ["NVDA", "MSFT", "AAPL"]
        assert [r.artifact_id for r in resp.items[0].runs] == ["a_nvda_new", "a_nvda_old"]
        assert [r.artifact_id for r in resp.items[1].runs] == ["a_msft_1", "a_msft_2"]
    finally:
        invalidate_dashboard_caches()


@pytest.mark.asyncio
async def test_signal_prices_usd_200_tickers_concurrent_wave_latency() -> None:
    """With 5 ms FX latency across 200 multi-market tickers (8 currencies), _signal_prices_usd finishes in one wave."""

    async def _fx(ccy: str) -> float:
        await asyncio.sleep(0.005)
        return 0.5

    data_layer = SimpleNamespace(fx_rate_to_usd=_fx)
    ccys = ("TWD", "HKD", "JPY", "EUR", "GBP", "KRW", "CNY", "CHF")
    quotes = {f"T{i:03d}": _quote(100.0 + i, ccys[i % len(ccys)]) for i in range(200)}

    t0 = time.perf_counter()
    out = await _signal_prices_usd(quotes, data_layer)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert len(out) == 200
    assert all(v is not None and v > 0 for v in out.values())
    # 200 serial 5ms calls would take >= 1000 ms; 1 concurrent wave of 8 takes ~5-20 ms.
    assert elapsed_ms < 150.0


@pytest.mark.asyncio
async def test_hit_rate_overlaps_store_count_with_signal_input_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """hit_rate must run store.count() concurrently with _collect_signal_inputs()."""
    invalidate_dashboard_caches()
    in_count = False
    in_fx = False
    both = asyncio.Event()

    async def _arrive(which: str) -> None:
        nonlocal in_count, in_fx
        if which == "count":
            in_count = True
        else:
            in_fx = True
        if in_count and in_fx:
            both.set()
        await asyncio.wait_for(both.wait(), timeout=2.0)

    class _OverlapStore:
        async def list_by_ticker(self, **_: Any) -> list[ArtifactSummary]:
            now = datetime.now(tz=UTC)
            return [
                ArtifactSummary(
                    id="art_2330",
                    ticker="2330.TW",
                    cross_tickers=[],
                    type="equity_research",
                    created_at=now - timedelta(days=2),
                    headline="TSMC",
                    source="pipeline",
                    archived=False,
                    entry_price=140.0,
                    target_price=200.0,
                    target_date=now + timedelta(days=180),
                    verdict="BUY",
                )
            ]

        async def count(self, **_: Any) -> int:
            await _arrive("count")
            return 1

    class _OverlapDataLayer:
        async def fx_rate_to_usd(self, ccy: str) -> float:
            await _arrive("fx")
            return 0.05

    async def _fake_quotes(tickers: list[str], data_layer: Any) -> dict[str, Quote | None]:
        return {"2330.TW": _quote(5000.0, "TWD")}

    monkeypatch.setattr(quote_batch_mod, "fetch_quotes_batch_cached", _fake_quotes)
    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                deps=SimpleNamespace(
                    artifact_store=_OverlapStore(),
                    data_layer=_OverlapDataLayer(),
                )
            )
        )
    )
    try:
        ov = await dash_mod.hit_rate(req, window="all", tickers="2330.TW")  # type: ignore[arg-type]
        assert ov.overall.n_total == 1
        assert ov.overall.n_closed == 1
        assert ov.overall.n_hit == 1  # 5000 * 0.05 = 250 USD >= 200 target
        assert ov.is_sampled is False
    finally:
        invalidate_dashboard_caches()
