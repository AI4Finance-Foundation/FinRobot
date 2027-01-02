"""Artifact-filtering, deduplication, and concurrency tests for valuation routes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict

from finrobot.artifact.models import (
    Artifact,
    ArtifactAssumptions,
    ArtifactComputeVersion,
    ArtifactInputs,
    ArtifactMeta,
    ArtifactOutputs,
)
from finrobot.artifact.sqlite_store import SqliteArtifactStore
from finrobot.engine.data.cache import DataCache
from finrobot.engine.data.interface import DataResult, ProviderError
from finrobot.engine.data.normalize.contracts import (
    NormalizedFinancials,
    NormalizedForwardEstimates,
    NormalizedPrice,
    PriceBar,
    Provenance,
)
from finrobot.engine.data.types import DataType
from finrobot.engine.models.financial import (
    CompanyFinancials,
    DCFInputs,
    DCFResult,
    LBOInputs,
    LBOResult,
    LBOYear,
    PeerComps,
)
from finrobot.routes.valuation import _gather_latest_results, router

UTC = timezone.utc
NOW = datetime(2026, 5, 21, tzinfo=UTC)


def _make_dcf_artifact(art_id: str, implied_price: float = 920.0) -> Artifact:
    dcf = DCFResult(
        cost_of_equity=0.10,
        wacc=0.082,
        projection_years=5,
        projected_revenue=[1000.0],
        projected_ebitda=[300.0],
        projected_fcf=[200.0],
        terminal_value=4000.0,
        pv_terminal=3000.0,
        pv_fcf_total=2000.0,
        enterprise_value=5000.0,
        equity_value=4800.0,
        implied_price=implied_price,
        sensitivity_table=None,
        inputs=DCFInputs(
            revenue_base=1000.0,
            revenue_growth_rates=[0.10],
            ebitda_margin=0.30,
            capex_pct_revenue=0.04,
            nwc_pct_revenue=0.02,
            da_pct_revenue=0.04,
            tax_rate=0.21,
            risk_free_rate=0.04,
            beta=1.2,
            equity_risk_premium=0.05,
            cost_of_debt=0.05,
            debt_ratio=0.2,
            terminal_growth_rate=0.025,
            shares_outstanding=2.4e9,
            net_debt=30e9,
        ),
    )
    return Artifact(
        id=art_id,
        ticker="NVDA",
        cross_tickers=[],
        type="dcf",
        inputs=ArtifactInputs(data_source="yfinance", data_fetched_at=NOW, raw_data={}),
        assumptions=ArtifactAssumptions(parameters={}),
        compute_version=ArtifactComputeVersion(version="0.1.0", formula_id="dcf"),
        outputs=ArtifactOutputs(structured=dcf.model_dump(mode="json")),
        meta=ArtifactMeta(created_at=NOW, source="pipeline:dcf"),
    )


def _make_lbo_artifact(art_id: str) -> Artifact:
    schedule = [
        LBOYear(
            year=i,
            revenue=100.0,
            ebitda=30.0,
            da=4.0,
            ebit=26.0,
            interest_expense=8.0,
            ebt=18.0,
            taxes=4.0,
            net_income=14.0,
            capex=4.0,
            delta_nwc=1.0,
            fcf=15.0,
            mandatory_amort=2.0,
            cash_sweep_amount=10.0,
            total_debt_paydown=12.0,
            ending_debt=max(0.0, 150.0 - 12.0 * i),
        )
        for i in range(1, 6)
    ]
    lbo = LBOResult(
        entry_ev=300.0,
        entry_debt=150.0,
        entry_equity=150.0,
        schedule=schedule,
        exit_ebitda=40.0,
        exit_ev=480.0,
        exit_equity=400.0,
        moic=2.67,
        irr=0.21,
        sensitivity={
            "entry_multiples": [9.0, 10.0, 11.0],
            "exit_multiples": [10.0, 11.0, 12.0],
            "irr_grid": [[0.2]] * 3,
            "moic_grid": [[2.5]] * 3,
        },
        irr_formula_warning=None,
    )
    return Artifact(
        id=art_id,
        ticker="NVDA",
        cross_tickers=[],
        type="lbo",
        inputs=ArtifactInputs(data_source="yfinance", data_fetched_at=NOW, raw_data={}),
        assumptions=ArtifactAssumptions(
            parameters=LBOInputs(
                ticker="NVDA",
                ltm_ebitda=30.0,
                entry_ev_ebitda=10.0,
                exit_ev_ebitda=11.0,
                holding_period_years=5,
                revenue_base=100.0,
                revenue_growth_rate=0.05,
                ebitda_margin=0.3,
            ).model_dump(mode="json")
        ),
        compute_version=ArtifactComputeVersion(version="0.1.0", formula_id="lbo"),
        outputs=ArtifactOutputs(structured=lbo.model_dump(mode="json")),
        meta=ArtifactMeta(created_at=NOW, source="pipeline:lbo"),
    )


def _make_comps_artifact(art_id: str) -> Artifact:
    target = CompanyFinancials(
        ticker="NVDA",
        revenue=60e9,
        ebitda=37e9,
        net_income=30e9,
        market_cap=2.1e12,
        gross_margin=0.75,
        operating_margin=0.62,
    )
    peer = CompanyFinancials(
        ticker="AMD",
        revenue=23e9,
        ebitda=5e9,
        net_income=1e9,
        market_cap=2.5e11,
        gross_margin=0.50,
        operating_margin=0.20,
    )
    comps = PeerComps(target=target, peers=[peer], median_pe=20.0, warnings=[])
    return Artifact(
        id=art_id,
        ticker="NVDA",
        cross_tickers=[],
        type="comps",
        inputs=ArtifactInputs(data_source="yfinance", data_fetched_at=NOW, raw_data={}),
        assumptions=ArtifactAssumptions(parameters={}),
        compute_version=ArtifactComputeVersion(version="0.1.0", formula_id="comps"),
        outputs=ArtifactOutputs(structured={"peer_analysis": comps.model_dump(mode="json")}),
        meta=ArtifactMeta(created_at=NOW, source="pipeline:comps"),
    )


def _make_unrelated_artifact(art_id: str, atype: str, minute: int = 0) -> Artifact:
    return Artifact(
        id=art_id,
        ticker="NVDA",
        cross_tickers=[],
        type=atype,
        inputs=ArtifactInputs(data_source="yfinance", data_fetched_at=NOW, raw_data={}),
        assumptions=ArtifactAssumptions(parameters={}),
        compute_version=ArtifactComputeVersion(version="0.1.0", formula_id=atype),
        outputs=ArtifactOutputs(structured={"summary": "news item", "body": "x" * 2048}),
        meta=ArtifactMeta(
            created_at=datetime(2026, 5, 21, 1, minute % 60, tzinfo=UTC),
            source=f"pipeline:{atype}",
        ),
    )


def _make_composite_equity_research(art_id: str, implied_price: float = 850.0) -> Artifact:
    dcf = _make_dcf_artifact("tmp", implied_price=implied_price)
    comps = _make_comps_artifact("tmp")
    return Artifact(
        id=art_id,
        ticker="NVDA",
        cross_tickers=[],
        type="equity_research",
        inputs=ArtifactInputs(data_source="yfinance", data_fetched_at=NOW, raw_data={}),
        assumptions=ArtifactAssumptions(parameters={}),
        compute_version=ArtifactComputeVersion(version="0.1.0", formula_id="equity_research"),
        outputs=ArtifactOutputs(
            structured={
                "financial_modeling": dcf.outputs.structured,
                "peer_analysis": comps.outputs.structured["peer_analysis"],
            }
        ),
        meta=ArtifactMeta(created_at=NOW, source="pipeline:equity_research"),
    )


def _make_composite_ic_memo(art_id: str, implied_price: float = 810.0) -> Artifact:
    dcf = _make_dcf_artifact("tmp", implied_price=implied_price)
    lbo = _make_lbo_artifact("tmp")
    return Artifact(
        id=art_id,
        ticker="NVDA",
        cross_tickers=[],
        type="ic_memo",
        inputs=ArtifactInputs(data_source="yfinance", data_fetched_at=NOW, raw_data={}),
        assumptions=ArtifactAssumptions(parameters={}),
        compute_version=ArtifactComputeVersion(version="0.1.0", formula_id="ic_memo"),
        outputs=ArtifactOutputs(
            structured={
                "dcf_result": dcf.outputs.structured,
                "lbo_result": lbo.outputs.structured,
            }
        ),
        meta=ArtifactMeta(created_at=NOW, source="pipeline:ic_memo"),
    )


def _make_corrupt_artifact(art_id: str, atype: str) -> Artifact:
    return Artifact(
        id=art_id,
        ticker="NVDA",
        cross_tickers=[],
        type=atype,
        inputs=ArtifactInputs(data_source="yfinance", data_fetched_at=NOW, raw_data={}),
        assumptions=ArtifactAssumptions(parameters={}),
        compute_version=ArtifactComputeVersion(version="0.1.0", formula_id=atype),
        outputs=ArtifactOutputs(structured={}),
        meta=ArtifactMeta(created_at=NOW, source=f"pipeline:{atype}"),
    )


class _InstrumentedDataLayer:
    """DataLayer stub recording canonical fetch counts, peak concurrency, and optional latency."""

    def __init__(
        self,
        *,
        delay_sec: float = 0.0,
        fail_forward: bool = False,
        reporting_currency: str = "USD",
        quote_currency: str = "USD",
        cache_db: Path | None = None,
    ) -> None:
        self._delay_sec = delay_sec
        self._fail_forward = fail_forward
        self._reporting_currency = reporting_currency
        self._quote_currency = quote_currency
        self._cache = DataCache(db_path=str(cache_db)) if cache_db is not None else None
        self.canonical_calls: list[DataType] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.historical_calls: list[tuple[str, str, int]] = []
        self.price_range_calls: list[tuple[str, str, str]] = []

    @property
    def cache(self) -> DataCache:
        assert self._cache is not None
        return self._cache

    async def fetch_canonical(
        self, data_type: DataType | str, ticker: str, **_: object
    ) -> NormalizedFinancials | NormalizedPrice | NormalizedForwardEstimates:
        dt = DataType(data_type)
        self.canonical_calls.append(dt)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self._delay_sec > 0:
                await asyncio.sleep(self._delay_sec)
            if dt == DataType.FORWARD_ESTIMATES:
                if self._fail_forward:
                    raise ProviderError("forward unavailable")
                return NormalizedForwardEstimates(
                    ticker=ticker,
                    rows=[{"date": "2027-09-30", "epsAvg": 8.6}],
                    provenance=Provenance(provider="stub", as_of=NOW, fetched_at=NOW),
                )
            if dt == DataType.PRICE:
                return NormalizedPrice(
                    ticker=ticker,
                    current_price=876.42,
                    quote_currency=self._quote_currency,
                    bars=[PriceBar(date=NOW.date(), close=876.42)],
                    provenance=Provenance(provider="stub", as_of=NOW, fetched_at=NOW),
                )
            return NormalizedFinancials(
                ticker=ticker,
                revenue=60e9,
                ebitda=37e9,
                net_income=30e9,
                total_debt=10e9,
                total_cash=20e9,
                shares_outstanding=2.4e9,
                market_cap=2.1e12,
                industry="Semiconductors",
                sector="Technology",
                reporting_currency=self._reporting_currency,
                as_of=NOW,
                provenance=Provenance(provider="stub", as_of=NOW, fetched_at=NOW),
            )
        finally:
            self.in_flight -= 1

    async def fetch_price_range(self, ticker: str, start: str, end: str) -> list[PriceBar]:
        self.price_range_calls.append((ticker, start, end))
        return [
            PriceBar(
                date=(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=i)).date(),
                close=800.0 + i,
            )
            for i in range(75)
        ]

    async def fetch_historical(
        self, data_type: DataType | str, ticker: str, years: int = 5, **_: object
    ) -> list[DataResult]:
        self.historical_calls.append((str(data_type), ticker, years))
        return [
            DataResult(
                data={
                    "fiscal_year": f"{y}-12-31",
                    "ebitda": 30e9 + y * 100,
                    "operating_cash_flow": 18e9,
                    "capital_expenditure": -2e9,
                    "total_debt": 10e9,
                    "total_cash": 20e9,
                    "shares_outstanding": 2.4e9,
                },
                provider="stub",
                ticker=ticker,
                data_type=DataType.FINANCIALS,
                timestamp=NOW,
            )
            for y in (2023, 2024, 2025)
        ]


class _StubSettings(BaseModel):
    fmp_api_key: str = ""


class _StubDeps(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    data_layer: Any
    settings: _StubSettings = _StubSettings()


@pytest.mark.asyncio
async def test_gather_latest_results_skips_unrelated_and_loads_concurrently(
    tmp_path: Path,
) -> None:
    """Unrelated artifacts are never fetched and valuation artifacts load concurrently."""
    store = SqliteArtifactStore(tmp_path / "artifacts.db")
    try:
        # 190 unrelated artifacts across non-valuation types
        for i in range(190):
            atype = ("earnings", "peer_research", "ad_hoc")[i % 3]
            await store.save(_make_unrelated_artifact(f"art_unrel_{i:03d}", atype, minute=i))

        # All 4 primary valuation types + shadowed composite report
        await store.save(_make_dcf_artifact("art_dcf_latest"))
        await store.save(_make_dcf_artifact("art_dcf_older", implied_price=700.0))
        await store.save(_make_comps_artifact("art_comps_latest"))
        await store.save(_make_lbo_artifact("art_lbo_latest"))
        await store.save(_make_composite_equity_research("art_eqr_shadowed"))

        fetched_ids: list[str] = []
        in_flight = 0
        max_in_flight = 0
        orig_get = store.get

        async def _tracked_get(artifact_id: str) -> Artifact | None:
            nonlocal in_flight, max_in_flight
            fetched_ids.append(artifact_id)
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.sleep(0.02)
                return await orig_get(artifact_id)
            finally:
                in_flight -= 1

        store.get = _tracked_get  # type: ignore[method-assign]

        dcf, peer_comps, _ddm, lbo = await _gather_latest_results(store, "NVDA")

        assert dcf is not None and dcf.implied_price == 920.0
        assert peer_comps is not None and peer_comps.median_pe == 20.0
        assert lbo is not None and lbo.irr == 0.21
        # Only the 3 existing primary valuation artifacts should be fetched — zero
        # unrelated news/filings/earnings/catalyst/macro and zero shadowed equity_research.
        assert set(fetched_ids) == {"art_dcf_latest", "art_comps_latest", "art_lbo_latest"}
        assert max_in_flight >= 2, f"Expected concurrent store.get(), got peak={max_in_flight}"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_gather_latest_results_composite_and_deletion_race_fallback(
    tmp_path: Path,
) -> None:
    """Verify composite fallback and next-candidate recovery when store.get() returns None."""
    store = SqliteArtifactStore(tmp_path / "fallback.db")
    try:
        d1 = _make_dcf_artifact("art_dcf_deleted", implied_price=999.0).model_copy(
            update={
                "meta": ArtifactMeta(
                    created_at=datetime(2026, 5, 21, 3, 0, tzinfo=UTC), source="pipeline:dcf"
                )
            }
        )
        d2 = _make_dcf_artifact("art_dcf_backup", implied_price=888.0).model_copy(
            update={
                "meta": ArtifactMeta(
                    created_at=datetime(2026, 5, 21, 2, 0, tzinfo=UTC), source="pipeline:dcf"
                )
            }
        )
        eqr = _make_composite_equity_research("art_eqr_1", implied_price=850.0).model_copy(
            update={
                "meta": ArtifactMeta(
                    created_at=datetime(2026, 5, 21, 1, 0, tzinfo=UTC),
                    source="pipeline:equity_research",
                )
            }
        )
        await store.save(d1)
        await store.save(d2)
        await store.save(eqr)

        orig_get = store.get
        seen: list[str] = []

        async def _flaky_get(artifact_id: str) -> Artifact | None:
            seen.append(artifact_id)
            if artifact_id == "art_dcf_deleted":
                return None  # Simulate concurrent deletion between list_by_ticker and get
            return await orig_get(artifact_id)

        store.get = _flaky_get  # type: ignore[method-assign]

        dcf, peer_comps, _ddm, _lbo = await _gather_latest_results(store, "NVDA")
        assert dcf is not None and dcf.implied_price == 888.0
        # equity_research also supplies peer_comps since standalone comps is absent
        assert peer_comps is not None and peer_comps.median_pe == 20.0
        # No artifact ID should ever be fetched twice
        assert len(seen) == len(set(seen))
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_gather_latest_results_deleted_comps_or_lbo_falls_back_to_composites() -> None:
    """Deleted comps/lbo with valid dcf must still lazily load equity_research/ic_memo."""

    class _FakeStore:
        def __init__(self, summaries: list[Any], artifacts: dict[str, Artifact | None]) -> None:
            self._summaries = summaries
            self._artifacts = artifacts
            self.fetched: list[str] = []

        async def list_by_ticker(self, **_: Any) -> list[Any]:
            return list(self._summaries)

        async def get(self, artifact_id: str) -> Artifact | None:
            self.fetched.append(artifact_id)
            return self._artifacts.get(artifact_id)

    def _sum(aid: str, atype: str) -> Any:
        return type("Summary", (), {"id": aid, "type": atype})()

    # Deleted comps + valid dcf -> equity_research must supply peer_comps
    store_comps = _FakeStore(
        [_sum("dcf_1", "dcf"), _sum("comps_deleted", "comps"), _sum("eqr_1", "equity_research")],
        {
            "dcf_1": _make_dcf_artifact("dcf_1", implied_price=920.0),
            "comps_deleted": None,
            "eqr_1": _make_composite_equity_research("eqr_1", implied_price=850.0),
        },
    )
    dcf, peer_comps, _ddm, _lbo = await _gather_latest_results(store_comps, "NVDA")  # type: ignore[arg-type]
    assert dcf is not None and dcf.implied_price == 920.0
    assert peer_comps is not None and peer_comps.median_pe == 20.0
    assert store_comps.fetched == ["dcf_1", "comps_deleted", "eqr_1"]

    # Deleted lbo + valid dcf -> ic_memo must supply lbo without fetching equity_research
    store_lbo = _FakeStore(
        [_sum("dcf_1", "dcf"), _sum("lbo_deleted", "lbo"), _sum("ic_1", "ic_memo")],
        {
            "dcf_1": _make_dcf_artifact("dcf_1", implied_price=920.0),
            "lbo_deleted": None,
            "ic_1": _make_composite_ic_memo("ic_1", implied_price=810.0),
        },
    )
    dcf2, _peers2, _ddm2, lbo2 = await _gather_latest_results(store_lbo, "NVDA")  # type: ignore[arg-type]
    assert dcf2 is not None and dcf2.implied_price == 920.0
    assert lbo2 is not None and lbo2.irr == 0.21
    assert store_lbo.fetched == ["dcf_1", "lbo_deleted", "ic_1"]


@pytest.mark.asyncio
async def test_gather_latest_results_does_not_stop_early_before_backup_or_composites() -> None:
    """Having all 4 primary types early in summaries must not drop later backups or composites."""

    class _FakeStore:
        def __init__(self, summaries: list[Any], artifacts: dict[str, Artifact | None]) -> None:
            self._summaries = summaries
            self._artifacts = artifacts
            self.fetched: list[str] = []

        async def list_by_ticker(self, **_: Any) -> list[Any]:
            return list(self._summaries)

        async def get(self, artifact_id: str) -> Artifact | None:
            self.fetched.append(artifact_id)
            return self._artifacts.get(artifact_id)

    def _sum(aid: str, atype: str) -> Any:
        return type("Summary", (), {"id": aid, "type": atype})()

    # Backup lbo appears AFTER all 4 primaries were seen -> backup lbo wins over ic_memo
    store_backup = _FakeStore(
        [
            _sum("dcf_1", "dcf"),
            _sum("comps_1", "comps"),
            _sum("ddm_1", "ddm"),
            _sum("lbo_deleted", "lbo"),
            _sum("lbo_backup", "lbo"),
            _sum("ic_1", "ic_memo"),
        ],
        {
            "dcf_1": _make_dcf_artifact("dcf_1"),
            "comps_1": _make_comps_artifact("comps_1"),
            "ddm_1": _make_corrupt_artifact("ddm_1", "ddm"),
            "lbo_deleted": None,
            "lbo_backup": _make_lbo_artifact("lbo_backup"),
            "ic_1": _make_composite_ic_memo("ic_1", implied_price=700.0),
        },
    )
    dcf, peer_comps, _ddm, lbo = await _gather_latest_results(store_backup, "NVDA")  # type: ignore[arg-type]
    assert dcf is not None and dcf.implied_price == 920.0
    assert peer_comps is not None and peer_comps.median_pe == 20.0
    assert lbo is not None and lbo.irr == 0.21
    assert "lbo_backup" in store_backup.fetched
    assert "ic_1" not in store_backup.fetched

    # Both lbo_deleted and lbo_backup return None -> ic_1 (which came after both) recovers lbo
    store_composite = _FakeStore(
        [
            _sum("dcf_1", "dcf"),
            _sum("comps_1", "comps"),
            _sum("ddm_1", "ddm"),
            _sum("lbo_deleted", "lbo"),
            _sum("lbo_backup", "lbo"),
            _sum("ic_1", "ic_memo"),
        ],
        {
            "dcf_1": _make_dcf_artifact("dcf_1"),
            "comps_1": _make_comps_artifact("comps_1"),
            "ddm_1": _make_corrupt_artifact("ddm_1", "ddm"),
            "lbo_deleted": None,
            "lbo_backup": None,
            "ic_1": _make_composite_ic_memo("ic_1", implied_price=700.0),
        },
    )
    _dcf2, _peers2, _ddm2, lbo2 = await _gather_latest_results(store_composite, "NVDA")  # type: ignore[arg-type]
    assert lbo2 is not None and lbo2.irr == 0.21
    assert "ic_1" in store_composite.fetched


@pytest.mark.asyncio
async def test_gather_latest_results_unparseable_primaries_fall_back_to_composites() -> None:
    """Corrupt/schema-drifted primary artifacts must fall back to parseable composite reports."""

    class _FakeStore:
        def __init__(self, summaries: list[Any], artifacts: dict[str, Artifact | None]) -> None:
            self._summaries = summaries
            self._artifacts = artifacts
            self.fetched: list[str] = []

        async def list_by_ticker(self, **_: Any) -> list[Any]:
            return list(self._summaries)

        async def get(self, artifact_id: str) -> Artifact | None:
            self.fetched.append(artifact_id)
            return self._artifacts.get(artifact_id)

    def _sum(aid: str, atype: str) -> Any:
        return type("Summary", (), {"id": aid, "type": atype})()

    # Corrupt dcf + corrupt comps + corrupt lbo -> recovers dcf/peers from eqr and lbo from ic_memo
    store = _FakeStore(
        [
            _sum("dcf_corrupt", "dcf"),
            _sum("comps_corrupt", "comps"),
            _sum("lbo_corrupt", "lbo"),
            _sum("eqr_1", "equity_research"),
            _sum("ic_1", "ic_memo"),
        ],
        {
            "dcf_corrupt": _make_corrupt_artifact("dcf_corrupt", "dcf"),
            "comps_corrupt": _make_corrupt_artifact("comps_corrupt", "comps"),
            "lbo_corrupt": _make_corrupt_artifact("lbo_corrupt", "lbo"),
            "eqr_1": _make_composite_equity_research("eqr_1", implied_price=850.0),
            "ic_1": _make_composite_ic_memo("ic_1", implied_price=810.0),
        },
    )
    dcf, peer_comps, _ddm, lbo = await _gather_latest_results(store, "NVDA")  # type: ignore[arg-type]
    assert dcf is not None and dcf.implied_price == 850.0
    assert peer_comps is not None and peer_comps.median_pe == 20.0
    assert lbo is not None and lbo.irr == 0.21
    assert set(store.fetched) == {"dcf_corrupt", "comps_corrupt", "lbo_corrupt", "eqr_1", "ic_1"}


@pytest.mark.asyncio
async def test_aggregate_route_deduplicates_canonical_fetches_and_runs_concurrently(
    tmp_path: Path,
) -> None:
    """GET /api/valuation/aggregate/{ticker} fetches each DataType once and runs concurrently."""
    store = SqliteArtifactStore(tmp_path / "agg.db")
    try:
        await store.save(_make_dcf_artifact("art_dcf_1"))
        await store.save(_make_comps_artifact("art_comps_1"))
        await store.save(_make_lbo_artifact("art_lbo_1"))
        for i in range(60):
            atype = ("earnings", "peer_research", "ad_hoc")[i % 3]
            await store.save(_make_unrelated_artifact(f"art_unrel_{i:03d}", atype, minute=i))

        layer = _InstrumentedDataLayer(delay_sec=0.02)
        app = FastAPI()
        app.include_router(router)
        app.state.artifact_store = store
        app.state.deps = _StubDeps(data_layer=layer)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.get("/api/valuation/aggregate/NVDA")

        assert resp.status_code == 200
        body = resp.json()
        assert body["ticker"] == "NVDA"
        assert body["current_price"] == 876.42
        method_names = {m["method"] for m in body["methods"]}
        assert {"dcf", "lbo", "comps_pe", "ev_ebitda"}.issubset(method_names)

        # Each canonical snapshot must be fetched exactly once (3 total vs 6 previously)
        assert sorted(layer.canonical_calls) == sorted(
            [DataType.PRICE, DataType.FINANCIALS, DataType.FORWARD_ESTIMATES]
        )
        # Canonical fetches + artifact loads + historical band run concurrently
        assert layer.max_in_flight == 3
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_aggregate_route_degrades_cleanly_when_forward_fetch_fails(tmp_path: Path) -> None:
    """ProviderError on FORWARD_ESTIMATES degrades gracefully without redundant retries."""
    store = SqliteArtifactStore(tmp_path / "fail_fwd.db")
    try:
        await store.save(_make_comps_artifact("art_comps_1"))
        layer = _InstrumentedDataLayer(fail_forward=True)
        app = FastAPI()
        app.include_router(router)
        app.state.artifact_store = store
        app.state.deps = _StubDeps(data_layer=layer)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.get("/api/valuation/aggregate/NVDA")

        assert resp.status_code == 200
        assert layer.canonical_calls.count(DataType.FORWARD_ESTIMATES) == 1
        assert layer.canonical_calls.count(DataType.FINANCIALS) == 1
        assert layer.canonical_calls.count(DataType.PRICE) == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_historical_bands_fetches_financials_once_on_cache_miss(tmp_path: Path) -> None:
    """GET /api/valuation/historical-bands/{ticker} reuses FINANCIALS across gate & override."""
    layer = _InstrumentedDataLayer(cache_db=tmp_path / "cache.db")
    app = FastAPI()
    app.include_router(router)
    app.state.deps = _StubDeps(data_layer=layer)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get("/api/valuation/historical-bands/NVDA?metric=ev_ebitda&years=3")

    assert resp.status_code == 200
    body = resp.json()
    assert body["sample_count"] > 0
    assert body["current"] is not None
    # FINANCIALS fetched once (reused between balance-sheet gate and _current_ev_ebitda_override)
    assert layer.canonical_calls.count(DataType.FINANCIALS) == 1
    assert layer.canonical_calls.count(DataType.PRICE) == 1
    await layer.cache.close()
