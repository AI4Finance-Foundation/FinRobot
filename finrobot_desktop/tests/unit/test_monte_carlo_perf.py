"""Equivalence, edge-case, and memory/scaling tests for optimized Monte Carlo DCF."""

from __future__ import annotations

import tracemalloc

import numpy as np
import pytest

from finrobot.engine.compute.operators.monte_carlo import (
    MIN_GORDON_SPREAD,
    MonteCarloResult,
    _bounded_perturb,
    _bounded_perturb_antithetic,
    _percentile_rank,
    _sorted_percentiles,
    run_monte_carlo,
)
from finrobot.engine.models.financial import DCFInputs


def _make_inputs(
    n_years: int = 5,
    *,
    terminal_nwc_pct_revenue: float | None = None,
    **overrides: float,
) -> DCFInputs:
    params: dict[str, object] = {
        "revenue_base": 400_000_000_000.0,
        "revenue_growth_rates": [0.06 - 0.003 * i for i in range(n_years)],
        "ebitda_margin": 0.30,
        "capex_pct_revenue": 0.06,
        "nwc_pct_revenue": 0.02,
        "terminal_nwc_pct_revenue": terminal_nwc_pct_revenue,
        "da_pct_revenue": 0.05,
        "tax_rate": 0.21,
        "risk_free_rate": 0.04,
        "beta": 1.2,
        "equity_risk_premium": 0.05,
        "cost_of_debt": 0.04,
        "debt_ratio": 0.25,
        "terminal_growth_rate": 0.025,
        "shares_outstanding": 15_500_000_000.0,
        "net_debt": 60_000_000_000.0,
    }
    params.update(overrides)
    return DCFInputs(**params)  # type: ignore[arg-type]


def _reference_monte_carlo(
    inputs: DCFInputs,
    current_price: float,
    *,
    n_simulations: int = 2_000,
    n_bins: int = 50,
    revenue_growth_std: float = 0.02,
    ebitda_margin_std: float = 0.02,
    wacc_std: float = 0.01,
    terminal_growth_std: float = 0.005,
    seed: int | None = None,
    mid_year: bool = False,
) -> MonteCarloResult:
    """Direct full-matrix reference implementation mirroring the pre-optimization algorithm."""
    rng = np.random.default_rng(seed)
    n_half = n_simulations // 2
    n_years = len(inputs.revenue_growth_rates)
    base_growth = np.array(inputs.revenue_growth_rates)

    growth_noise_half = rng.normal(0, revenue_growth_std, size=(n_half, n_years))
    sim_growth = base_growth[np.newaxis, :] + np.concatenate(
        [growth_noise_half, -growth_noise_half], axis=0
    )
    sim_margin = _bounded_perturb(
        inputs.ebitda_margin,
        np.concatenate(
            [
                (m := rng.normal(0, ebitda_margin_std, size=n_half)),
                -m,
            ]
        ),
        0.01,
    )
    sim_tgr = _bounded_perturb(
        inputs.terminal_growth_rate,
        np.concatenate(
            [
                (tg := rng.normal(0, terminal_growth_std, size=n_half)),
                -tg,
            ]
        ),
        0.005,
    )
    sim_rfr = _bounded_perturb(
        inputs.risk_free_rate,
        np.concatenate([(r := rng.normal(0, wacc_std * 0.5, size=n_half)), -r]),
        0.005,
    )
    sim_erp = _bounded_perturb(
        inputs.equity_risk_premium,
        np.concatenate([(e := rng.normal(0, wacc_std, size=n_half)), -e]),
        0.02,
    )
    sim_beta = _bounded_perturb(
        inputs.beta,
        np.concatenate([(b := rng.normal(0, wacc_std * 10, size=n_half)), -b]),
        0.3,
    )
    sim_coe = sim_rfr + sim_beta * sim_erp
    sim_wacc = (1.0 - inputs.debt_ratio) * sim_coe + inputs.debt_ratio * inputs.cost_of_debt * (
        1.0 - inputs.tax_rate
    )
    sim_tgr = np.minimum(sim_tgr, sim_wacc - MIN_GORDON_SPREAD)

    sim_revenue = inputs.revenue_base * np.cumprod(1.0 + sim_growth, axis=1)
    sim_ebitda = sim_revenue * sim_margin[:, np.newaxis]
    sim_da = sim_revenue * inputs.da_pct_revenue
    sim_ebit = sim_ebitda - sim_da
    sim_fcf = (
        sim_ebit * (1.0 - inputs.tax_rate)
        + sim_da
        - sim_revenue * inputs.capex_pct_revenue
        - sim_revenue * inputs.nwc_pct_revenue
    )
    offset = 0.5 if mid_year else 0.0
    periods = np.arange(1, n_years + 1, dtype=np.float64) - offset
    discount_factors = 1.0 / (1.0 + sim_wacc[:, np.newaxis]) ** periods[np.newaxis, :]
    pv_fcf_total = np.sum(sim_fcf * discount_factors, axis=1)

    terminal_anchor = min(inputs.da_pct_revenue, inputs.capex_pct_revenue)
    terminal_nwc_pct = (
        inputs.terminal_nwc_pct_revenue
        if inputs.terminal_nwc_pct_revenue is not None
        else inputs.nwc_pct_revenue
    )
    terminal_rev = sim_revenue[:, -1]
    terminal_da = terminal_rev * terminal_anchor
    terminal_fcf = (
        (terminal_rev * sim_margin - terminal_da) * (1.0 - inputs.tax_rate)
        + terminal_da
        - terminal_da * (1.0 + sim_tgr)
        - terminal_rev * terminal_nwc_pct
    )
    terminal_value = terminal_fcf * (1.0 + sim_tgr) / (sim_wacc - sim_tgr)
    pv_terminal = terminal_value / (1.0 + sim_wacc) ** (n_years - offset)
    implied_prices = (pv_fcf_total + pv_terminal - inputs.net_debt) / inputs.shares_outstanding
    implied_prices = np.where(terminal_fcf > 0.0, implied_prices, -np.inf)

    positive_mask = implied_prices >= 0.005
    positive_prices = implied_prices[positive_mask]
    q1 = float(np.percentile(positive_prices, 25))
    q3 = float(np.percentile(positive_prices, 75))
    iqr = q3 - q1
    valid_prices = implied_prices[
        positive_mask & (implied_prices >= q1 - 3.0 * iqr) & (implied_prices <= q3 + 3.0 * iqr)
    ]
    valid_prices.sort()
    pct_keys = [5, 10, 25, 50, 75, 90, 95]
    pct_values = np.percentile(valid_prices, pct_keys)
    counts_arr, edges_arr = np.histogram(valid_prices, bins=n_bins)
    current_pct = _percentile_rank(np.round(valid_prices, 2), round(current_price, 2))
    return MonteCarloResult(
        implied_prices=[round(float(p), 2) for p in valid_prices],
        percentiles={str(p): round(float(v), 2) for p, v in zip(pct_keys, pct_values)},
        mean=round(float(np.mean(valid_prices)), 2),
        std=round(float(np.std(valid_prices, ddof=1)) if len(valid_prices) > 1 else 0.0, 2),
        current_price_percentile=round(current_pct, 1),
        histogram_bins=[round(float(b), 2) for b in edges_arr],
        histogram_counts=[int(c) for c in counts_arr],
        n_valid=len(valid_prices),
        assumptions_used={
            "n_simulations": n_simulations,
            "valid_simulations": len(valid_prices),
            "revenue_growth_std": revenue_growth_std,
            "ebitda_margin_std": ebitda_margin_std,
            "wacc_std": wacc_std,
            "terminal_growth_std": terminal_growth_std,
            "variance_reduction": "antithetic_variates",
            "mid_year_convention": mid_year,
            "seed": seed,
        },
    )


@pytest.mark.parametrize("n_years", [1, 5, 10])
@pytest.mark.parametrize("mid_year", [False, True])
@pytest.mark.parametrize("seed", [7, 12345])
def test_tiled_monte_carlo_matches_full_matrix_reference(
    n_years: int, mid_year: bool, seed: int
) -> None:
    inputs = _make_inputs(n_years)
    ref = _reference_monte_carlo(inputs, 160.0, n_simulations=2_000, seed=seed, mid_year=mid_year)
    opt = run_monte_carlo(inputs, 160.0, n_simulations=2_000, seed=seed, mid_year=mid_year)

    assert opt.n_valid == ref.n_valid
    assert opt.percentiles == ref.percentiles
    assert opt.mean == ref.mean
    assert opt.std == ref.std
    assert opt.current_price_percentile == ref.current_price_percentile
    assert opt.histogram_bins == ref.histogram_bins
    assert opt.histogram_counts == ref.histogram_counts
    assert opt.assumptions_used == ref.assumptions_used
    # Continuous random prices match to the cent (allowing only binary-decimal half-cent boundary).
    assert len(opt.implied_prices) == len(ref.implied_prices)
    max_cent_diff = max(abs(a - b) for a, b in zip(opt.implied_prices, ref.implied_prices))
    assert max_cent_diff <= 0.01 + 1e-9


def test_terminal_nwc_override_matches_reference() -> None:
    inputs = _make_inputs(5, terminal_nwc_pct_revenue=0.005)
    for mid_year in (False, True):
        ref = _reference_monte_carlo(inputs, 160.0, n_simulations=1_000, seed=42, mid_year=mid_year)
        opt = run_monte_carlo(inputs, 160.0, n_simulations=1_000, seed=42, mid_year=mid_year)
        assert opt.percentiles == ref.percentiles
        assert opt.n_valid == ref.n_valid


def test_bounded_perturb_antithetic_matches_reference() -> None:
    rng = np.random.default_rng(99)
    z = rng.normal(0.0, 0.05, size=500)
    for base, floor in [(0.05, 0.01), (0.01, 0.01), (0.003, 0.005)]:
        expected = _bounded_perturb(base, np.concatenate([z, -z]), floor)
        actual = _bounded_perturb_antithetic(base, z, floor)
        np.testing.assert_array_equal(actual, expected)


@pytest.mark.parametrize("m", [100, 101, 102, 103, 250, 997, 10_000])
def test_sorted_percentiles_matches_numpy_percentile(m: int) -> None:
    rng = np.random.default_rng(m)
    prices = np.sort(rng.uniform(0.01, 50_000.0, size=m))
    pct_keys = (5, 10, 25, 50, 75, 90, 95)
    expected = {
        str(p): round(float(v), 2) for p, v in zip(pct_keys, np.percentile(prices, pct_keys))
    }
    assert _sorted_percentiles(prices, pct_keys) == expected


def test_large_100k_monte_carlo_peak_memory_bounded() -> None:
    """At N=100,000, T=10, eliminating the ~15 (N, T) float64 matrices keeps peak
    Python/NumPy allocations far below the ~96 MiB materialized-matrix baseline."""
    inputs = _make_inputs(10)
    # Warm up allocator once before tracing.
    run_monte_carlo(inputs, 160.0, n_simulations=1_000, seed=1)

    tracemalloc.start()
    try:
        res = run_monte_carlo(inputs, 160.0, n_simulations=100_000, seed=12345, mid_year=True)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert res.n_valid > 95_000
    assert len(res.implied_prices) == res.n_valid
    # Output list[float] alone is ~3.3 MiB plus 1D float64 buffers (~20 MiB peak);
    # baseline materialized ~96 MiB of (N, T) arrays.
    assert peak_bytes < 35 * 1024 * 1024


@pytest.mark.parametrize(
    "param_name",
    [
        "revenue_growth_std",
        "ebitda_margin_std",
        "wacc_std",
        "terminal_growth_std",
    ],
)
@pytest.mark.parametrize("bad_value", [-0.02, -1e-9, float("nan")])
def test_run_monte_carlo_rejects_negative_and_nan_stds(param_name: str, bad_value: float) -> None:
    inputs = _make_inputs(5)
    with pytest.raises(ValueError, match=rf"{param_name} must be non-negative"):
        run_monte_carlo(inputs, 160.0, n_simulations=200, seed=42, **{param_name: bad_value})
