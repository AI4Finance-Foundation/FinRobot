"""Regression tests for POST /api/compute/dcf-seed sensitivity table alignment."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from finrobot.engine.models.financial import (
    BalanceSheet,
    DCFInputs,
    FinancialData,
    IncomeStatement,
    MarketData,
    ValuationMetrics,
)
from finrobot.routes.compute import router as compute_router


def _sample_inputs() -> DCFInputs:
    return DCFInputs(
        revenue_base=100_000_000_000.0,
        revenue_growth_rates=[0.08, 0.07, 0.06, 0.05, 0.04],
        ebitda_margin=0.35,
        capex_pct_revenue=0.05,
        nwc_pct_revenue=0.02,
        da_pct_revenue=0.04,
        tax_rate=0.21,
        risk_free_rate=0.04,
        beta=1.1,
        equity_risk_premium=0.05,
        cost_of_debt=0.04,
        debt_ratio=0.10,
        terminal_growth_rate=0.025,
        shares_outstanding=1_000_000_000.0,
        net_debt=10_000_000_000.0,
    )


def _sample_financials() -> FinancialData:
    return FinancialData(
        ticker="AAPL",
        timestamp=datetime.now(tz=timezone.utc),
        income=IncomeStatement(revenue=100_000_000_000.0),
        balance=BalanceSheet(total_debt=20_000_000_000.0, total_cash=10_000_000_000.0),
        market=MarketData(
            market_cap=1_000_000_000_000.0,
            shares_outstanding=1_000_000_000.0,
            current_price=200.0,
        ),
        valuation=ValuationMetrics(),
    )


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(compute_router)
    app.state.engine_ready = True
    app.state.deps = object()
    return TestClient(app)


def test_dcf_seed_sensitivity_centers_on_tg_override() -> None:
    """When tg_override is supplied, sensitivity_table.tg_values must center on
    tg_override (not the un-overridden seeded inputs.terminal_growth_rate) and
    its center cell must equal result.implied_price."""
    inputs = _sample_inputs()
    with patch(
        "finrobot.routes.compute._seed_dcf_inputs_for_ticker",
        new=AsyncMock(return_value=(_sample_financials(), inputs)),
    ):
        resp = _client().post(
            "/api/compute/dcf-seed",
            json={
                "ticker": "AAPL",
                "wacc_override": 0.10,
                "tg_override": 0.04,
                "include_reverse": False,
            },
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    result = body["result"]
    table = result["sensitivity_table"]
    assert table is not None
    tg_idx = next(
        (i for i, g in enumerate(table["tg_values"]) if g == pytest.approx(0.04)),
        None,
    )
    assert tg_idx is not None, f"tg_override 0.04 missing from {table['tg_values']}"
    wacc_idx = next(
        (i for i, w in enumerate(table["wacc_values"]) if w == pytest.approx(0.10)),
        None,
    )
    assert wacc_idx is not None, f"wacc 0.10 missing from {table['wacc_values']}"
    center_price = table["implied_prices"][wacc_idx][tg_idx]
    assert center_price == pytest.approx(result["implied_price"], rel=1e-9)


@pytest.mark.parametrize(
    ("wacc_override", "tg_override"),
    [
        (0.10, None),
        (0.10, 0.035),
    ],
)
def test_dcf_seed_sensitivity_matches_mid_year_implied_price(
    wacc_override: float,
    tg_override: float | None,
) -> None:
    """When mid_year=True, calculate_sensitivity must receive mid_year=True so
    the sensitivity grid uses the same discounting convention as result.implied_price."""
    inputs = _sample_inputs()
    with patch(
        "finrobot.routes.compute._seed_dcf_inputs_for_ticker",
        new=AsyncMock(return_value=(_sample_financials(), inputs)),
    ):
        resp_mid = _client().post(
            "/api/compute/dcf-seed",
            json={
                "ticker": "AAPL",
                "wacc_override": wacc_override,
                "tg_override": tg_override,
                "mid_year": True,
                "include_reverse": False,
            },
        )
        resp_ye = _client().post(
            "/api/compute/dcf-seed",
            json={
                "ticker": "AAPL",
                "wacc_override": wacc_override,
                "tg_override": tg_override,
                "mid_year": False,
                "include_reverse": False,
            },
        )
    assert resp_mid.status_code == 200, resp_mid.text
    assert resp_ye.status_code == 200, resp_ye.text
    mid_res = resp_mid.json()["result"]
    ye_res = resp_ye.json()["result"]
    assert mid_res["implied_price"] > ye_res["implied_price"]

    table = mid_res["sensitivity_table"]
    expected_tg = tg_override if tg_override is not None else inputs.terminal_growth_rate
    wacc_idx = next(
        i for i, w in enumerate(table["wacc_values"]) if w == pytest.approx(wacc_override)
    )
    tg_idx = next(i for i, g in enumerate(table["tg_values"]) if g == pytest.approx(expected_tg))
    assert table["implied_prices"][wacc_idx][tg_idx] == pytest.approx(
        mid_res["implied_price"], rel=1e-9
    )
