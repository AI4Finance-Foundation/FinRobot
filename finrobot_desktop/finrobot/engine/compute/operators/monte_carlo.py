"""Monte Carlo fair value simulation — NumPy-vectorized.

Runs N DCF simulations with randomized assumption distributions
to produce a probability distribution of implied share prices.

This is deterministic code the LLM cannot replicate: it runs thousands of
DCF valuations with statistically varied inputs and computes percentile
statistics on the resulting price distribution.

Performance: vectorized with NumPy using cache-tiled antithetic column
recurrence, recursive discount factors, and algebraic FCF folding so no
``(N, n_years)`` intermediate matrices are materialized beyond the initial
growth draw.
"""

from __future__ import annotations

import zlib
from datetime import datetime, timezone
from typing import Any

import numpy as np
from pydantic import BaseModel, Field, field_validator

from finrobot.engine.models.financial import DCFInputs
from finrobot.engine.models.valuation_thresholds import MIN_GORDON_SPREAD


class MonteCarloResult(BaseModel):
    """Result of Monte Carlo DCF simulation."""

    implied_prices: list[float] = Field(description="All valid simulated prices, sorted")
    percentiles: dict[str, float] = Field(
        description="Percentile -> price mapping, e.g. {'5': 165.2, '50': 198.0}"
    )
    mean: float
    std: float
    current_price_percentile: float = Field(
        description="Where current price falls in distribution (0-100)"
    )
    histogram_bins: list[float] = Field(description="Bin edges for histogram")
    histogram_counts: list[int] = Field(description="Counts per histogram bin")
    assumptions_used: dict[str, Any] = Field(description="Distribution parameters used")
    n_valid: int = Field(description="Number of valid simulations (out of n_simulations)")


# Tile width for the 1D column-by-column antithetic recurrence. Each float64
# scratch vector is 4096 * 8 = 32 KiB (fits inside a typical 48 KiB L1d cache),
# and all 7 active tile buffers (~224 KiB) stay well inside L2 while amortizing
# loop overhead across ~13 tiles at N = 100,000.
_DCF_TILE_SIZE = 4096
_PCT_KEYS: tuple[int, ...] = (5, 10, 25, 50, 75, 90, 95)
_PCT_LABELS: tuple[str, ...] = tuple(str(p) for p in _PCT_KEYS)


def _bounded_perturb(base: float, noise: np.ndarray, floor: float) -> np.ndarray:
    """Apply Gaussian ``noise`` to ``base`` with a domain floor, preserving
    antithetic symmetry.

    Clips to ``[base - d, base + d]`` where ``d = base - floor``: the upper
    bound mirrors the floor around the base, so every antithetic pair
    ``(Z, -Z)`` stays mirrored and the input mean is EXACTLY ``base``. The
    old one-sided ``np.maximum(floor, base + noise)`` truncated only the
    lower tail, biasing the input upward (probe: E[tgr] 1.198% for base
    1.0%, std 1.0%) — defeating the very cancellation the antithetic
    pairing (Glasserman Ch. 4) is for.

    When ``base <= floor`` (legal model input — e.g. risk_free_rate 0.3% in
    a zero-rate regime, beta 0.2 for a low-vol utility), every draw collapses
    to ``base``: the simulation honours the input as given, exactly like
    calculate_dcf, instead of silently rewriting it to the floor (which broke
    the std=0 MC == DCF equivalence by up to -15.9% for beta 0.2).
    """
    d = max(base - floor, 0.0)
    return np.clip(base + noise, base - d, base + d)


def _bounded_perturb_antithetic(base: float, noise_half: np.ndarray, floor: float) -> np.ndarray:
    """Antithetic counterpart of :func:`_bounded_perturb` operating directly on
    the ``n_half`` draws without materializing concatenated mirror arrays."""
    d = max(base - floor, 0.0)
    lo = base - d
    hi = base + d
    n_half = len(noise_half)
    out = np.empty(n_half * 2, dtype=np.float64)
    pos = out[:n_half]
    neg = out[n_half:]
    np.add(base, noise_half, out=pos)
    np.clip(pos, lo, hi, out=pos)
    np.subtract(base, noise_half, out=neg)
    np.clip(neg, lo, hi, out=neg)
    return out


def _sorted_percentiles(
    sorted_prices: np.ndarray, pct_keys: tuple[int, ...] = _PCT_KEYS
) -> dict[str, float]:
    """Compute linear-interpolation percentiles in O(|keys|) from an already-sorted
    1D float64 array without copying or partial sorting."""
    m = len(sorted_prices)
    scale = m - 1
    out: dict[str, float] = {}
    for p in pct_keys:
        idx = (p / 100.0) * scale
        lo = int(idx)
        hi = lo + 1
        if hi >= m:
            out[str(p)] = round(float(sorted_prices[m - 1]), 2)
        else:
            frac = idx - lo
            v_lo = float(sorted_prices[lo])
            out[str(p)] = round(v_lo + frac * (float(sorted_prices[hi]) - v_lo), 2)
    return out


def _percentile_rank(sorted_prices: np.ndarray, x: float) -> float:
    """Percentile rank of ``x`` in ``sorted_prices`` with midpoint ties —
    the scipy.stats.percentileofscore(kind="mean") convention.

    ``side="right"`` alone counted values EQUAL to ``x`` as below it, so a
    degenerate distribution (all stds → 0) with the current price exactly on
    the point mass read 100% instead of the honest 50%.

    Callers must compare at the precision the result contract publishes
    (2 decimals — prices_list/percentiles are all rounded): an unrounded
    point mass at 82.8312 vs a 2-decimal current price of 82.83 is not an
    array tie, yet the user sees both printed as $82.83.
    """
    below = int(np.searchsorted(sorted_prices, x, side="left"))
    at_or_below = int(np.searchsorted(sorted_prices, x, side="right"))
    return ((below + at_or_below) / 2) / len(sorted_prices) * 100


def deterministic_seed(ticker: str, as_of: str | None = None) -> int:
    """Deterministic RNG seed for production call sites — ``crc32(ticker:date)``.

    Same ticker re-simulated on the same (UTC) day reproduces a bit-identical
    distribution, so two renders of one report never disagree on the MC band.
    The day boundary is UTC because every other as-of stamp in the engine is;
    pass ``as_of`` (ISO date) explicitly when the caller already carries one.
    """
    day = as_of or datetime.now(tz=timezone.utc).date().isoformat()
    return zlib.crc32(f"{ticker}:{day}".encode())


class MonteCarloRequest(BaseModel):
    """Request body for Monte Carlo endpoint."""

    inputs: DCFInputs
    current_price: float = Field(gt=0)
    n_simulations: int = Field(default=10_000, ge=100, le=100_000)
    n_bins: int = Field(default=50, ge=10, le=200)
    revenue_growth_std: float = Field(default=0.02, ge=0, le=0.10)
    ebitda_margin_std: float = Field(default=0.02, ge=0, le=0.10)
    wacc_std: float = Field(default=0.01, ge=0, le=0.05)
    terminal_growth_std: float = Field(default=0.005, ge=0, le=0.02)
    mid_year: bool = Field(default=False)
    seed: int | None = Field(
        default=None,
        description="RNG seed for bit-identical reruns; recorded in assumptions_used.",
    )

    @field_validator("n_simulations")
    @classmethod
    def _validate_even_simulation_count(cls, value: int) -> int:
        if value % 2:
            raise ValueError("n_simulations must be even for antithetic variates.")
        return value


def run_monte_carlo(
    inputs: DCFInputs,
    current_price: float,
    n_simulations: int = 10_000,
    n_bins: int = 50,
    revenue_growth_std: float = 0.02,
    ebitda_margin_std: float = 0.02,
    wacc_std: float = 0.01,
    terminal_growth_std: float = 0.005,
    seed: int | None = None,
    mid_year: bool = False,
) -> MonteCarloResult:
    """Run N DCF simulations with randomized assumptions — fully vectorized.

    All N simulations execute as NumPy array operations: revenue projections,
    FCF computation, discounting, and terminal value are computed across all
    simulations simultaneously. No Python for-loop over simulations.

    Uses antithetic variates for variance reduction: generates N/2 random draws,
    then mirrors them (negates the noise) to create N total simulations. Because
    DCF valuation is monotonic in its inputs (higher growth → higher price),
    the paired simulations are negatively correlated, reducing estimator variance
    by ~30-50% compared to plain random sampling at zero computational cost.
    Reference: Glasserman, "Monte Carlo Methods in Financial Engineering", Ch. 4.

    Each simulation perturbs the base assumptions with Gaussian noise:
    - Revenue growth rates: each year +-revenue_growth_std
    - EBITDA margin: +-ebitda_margin_std
    - WACC (via CAPM components): +-wacc_std
    - Terminal growth rate: +-terminal_growth_std

    Args:
        inputs: Base DCF assumptions (from pipeline or user).
        current_price: Current stock price for percentile calculation.
        n_simulations: Number of Monte Carlo iterations.
        n_bins: Number of histogram bins.
        revenue_growth_std: Std dev for revenue growth perturbation.
        ebitda_margin_std: Std dev for EBITDA margin perturbation.
        wacc_std: Std dev for WACC component perturbation.
        terminal_growth_std: Std dev for terminal growth perturbation.
        seed: Optional RNG seed for reproducibility (used in tests).
        mid_year: If True, use mid-year discounting convention (consistent
            with calculate_dcf mid_year parameter). Typically increases
            valuations by 3-6%.

    Returns:
        MonteCarloResult with distribution statistics.

    Raises:
        ValueError: If fewer than 100 valid simulations complete.
    """
    if n_simulations % 2:
        raise ValueError("n_simulations must be even for antithetic variates.")
    for _name, _std in (
        ("revenue_growth_std", revenue_growth_std),
        ("ebitda_margin_std", ebitda_margin_std),
        ("wacc_std", wacc_std),
        ("terminal_growth_std", terminal_growth_std),
    ):
        if not (_std >= 0.0):
            raise ValueError(f"{_name} must be non-negative, got {_std!r}")

    rng = np.random.default_rng(seed)
    n_years = len(inputs.revenue_growth_rates)
    base_growth = np.asarray(inputs.revenue_growth_rates, dtype=np.float64)

    # --- Antithetic variates: generate N/2 draws, mirror to get N total ---
    # For each noise vector Z, we also use -Z. The paired simulations are
    # negatively correlated (high-growth paired with low-growth), reducing
    # the variance of the mean estimator.
    n_half = n_simulations // 2
    n = n_half * 2  # ensure even count

    # Revenue growth: (n_half, n_years) — only (N/2, T) array ever allocated,
    # consumed in L1d/L2-sized tiles below and freed before post-processing.
    growth_noise_half = rng.normal(0.0, revenue_growth_std, size=(n_half, n_years))

    # Domain floors below are applied via _bounded_perturb_antithetic (symmetric
    # clip), never a one-sided np.maximum — see _bounded_perturb's docstring.
    scratch = np.empty(n_half, dtype=np.float64)

    # EBITDA margin: (n,) vector, domain floor 1%
    rng.standard_normal(out=scratch)
    scratch *= ebitda_margin_std
    sim_margin = _bounded_perturb_antithetic(inputs.ebitda_margin, scratch, 0.01)

    # Terminal growth rate: (n,) vector, domain floor 0.5%
    rng.standard_normal(out=scratch)
    scratch *= terminal_growth_std
    sim_tgr = _bounded_perturb_antithetic(inputs.terminal_growth_rate, scratch, 0.005)

    # WACC via CAPM: perturb risk-free rate, ERP, beta → compute WACC vectorized.
    # Beta noise scales with the wacc_std knob like the other CAPM components
    # (×10 preserves the long-standing default: wacc_std=0.01 ↔ beta std 0.1).
    # A hardcoded 0.1 broke the "all stds=0 → degenerate point distribution"
    # invariant that the perturbation→0 equivalence test (MC == calculate_dcf)
    # relies on.
    rng.standard_normal(out=scratch)
    scratch *= wacc_std * 0.5
    sim_rfr = _bounded_perturb_antithetic(inputs.risk_free_rate, scratch, 0.005)

    rng.standard_normal(out=scratch)
    scratch *= wacc_std
    sim_erp = _bounded_perturb_antithetic(inputs.equity_risk_premium, scratch, 0.02)

    rng.standard_normal(out=scratch)
    scratch *= wacc_std * 10.0
    sim_beta = _bounded_perturb_antithetic(inputs.beta, scratch, 0.3)
    del scratch

    # CAPM: CoE = rf + beta * ERP
    sim_coe = sim_rfr + sim_beta * sim_erp
    equity_ratio = 1.0 - inputs.debt_ratio
    after_tax_debt = inputs.cost_of_debt * (1.0 - inputs.tax_rate)
    sim_wacc = equity_ratio * sim_coe + inputs.debt_ratio * after_tax_debt  # (n,)

    # Gordon Growth requires WACC > TGR — clamp per-path draws to the shared
    # forward-Gordon floor (calculate_dcf raises below it; sensitivity cells
    # render None; MC clamps because the violation here is a perturbation
    # tail, not the base input). Single authority: MIN_GORDON_SPREAD.
    np.minimum(sim_tgr, sim_wacc - MIN_GORDON_SPREAD, out=sim_tgr)

    # --- Algebraic FCF folding ---
    # Standard FCF: EBIT(1-T) + D&A - CapEx - ΔNWC
    #   = revenue * [(margin - da_pct) * (1 - T) + da_pct - capex_pct - nwc_pct]
    # Because margin and all revenue percentages are time-invariant along a path,
    # the bracketed scalar pulls out of every year's FCF calculation (eliminating
    # 7 separate (N, n_years) intermediate arrays).
    da_pct = inputs.da_pct_revenue
    one_minus_tax = 1.0 - inputs.tax_rate
    fcf_factor = (
        (sim_margin - da_pct) * one_minus_tax
        + da_pct
        - inputs.capex_pct_revenue
        - inputs.nwc_pct_revenue
    )

    # --- Cache-tiled 1D revenue & recursive-discount accumulation ---
    # Discount factor at period (t + 1 - offset) = inv_wacc ** (t + 1 - offset)
    # computed by recurrence (disc *= inv_wacc) instead of N * n_years pow() calls.
    rev_base = inputs.revenue_base
    inv_wacc = 1.0 / (1.0 + sim_wacc)
    sqrt_inv_wacc = np.sqrt(inv_wacc) if mid_year else None

    fcf_pos = fcf_factor[:n_half]
    fcf_neg = fcf_factor[n_half:]
    inv_pos = inv_wacc[:n_half]
    inv_neg = inv_wacc[n_half:]
    sqrt_pos = sqrt_inv_wacc[:n_half] if sqrt_inv_wacc is not None else None
    sqrt_neg = sqrt_inv_wacc[n_half:] if sqrt_inv_wacc is not None else None

    pv_fcf_total = np.empty(n, dtype=np.float64)
    terminal_rev = np.empty(n, dtype=np.float64)
    pv_term_disc = np.empty(n, dtype=np.float64)

    tile = min(_DCF_TILE_SIZE, n_half)
    r_p = np.empty(tile, dtype=np.float64)
    r_n = np.empty(tile, dtype=np.float64)
    acc_p = np.empty(tile, dtype=np.float64)
    acc_n = np.empty(tile, dtype=np.float64)
    dv_p = np.empty(tile, dtype=np.float64)
    dv_n = np.empty(tile, dtype=np.float64)
    tmp = np.empty(tile, dtype=np.float64)

    for start in range(0, n_half, tile):
        end = min(start + tile, n_half)
        k = end - start
        g_pos = growth_noise_half[start:end]
        rp = r_p[:k]
        rn = r_n[:k]
        ap = acc_p[:k]
        an = acc_n[:k]
        dp = dv_p[:k]
        dn = dv_n[:k]
        tv = tmp[:k]

        ip = inv_pos[start:end]
        ineg = inv_neg[start:end]
        if sqrt_pos is not None and sqrt_neg is not None:
            dp[:] = sqrt_pos[start:end]
            dn[:] = sqrt_neg[start:end]
        else:
            dp[:] = ip
            dn[:] = ineg

        # Year 0
        np.add(base_growth[0], g_pos[:, 0], out=tv)
        tv += 1.0
        np.multiply(rev_base, tv, out=rp)

        np.subtract(base_growth[0], g_pos[:, 0], out=tv)
        tv += 1.0
        np.multiply(rev_base, tv, out=rn)

        np.multiply(rp, dp, out=ap)
        np.multiply(rn, dn, out=an)

        # Years 1..n_years-1
        for t in range(1, n_years):
            dp *= ip
            dn *= ineg
            gt = g_pos[:, t]

            np.add(base_growth[t], gt, out=tv)
            tv += 1.0
            rp *= tv
            np.multiply(rp, dp, out=tv)
            ap += tv

            np.subtract(base_growth[t], gt, out=tv)
            tv += 1.0
            rn *= tv
            np.multiply(rn, dn, out=tv)
            an += tv

        ap *= fcf_pos[start:end]
        an *= fcf_neg[start:end]
        pv_fcf_total[start:end] = ap
        pv_fcf_total[start + n_half : end + n_half] = an
        terminal_rev[start:end] = rp
        terminal_rev[start + n_half : end + n_half] = rn
        pv_term_disc[start:end] = dp
        pv_term_disc[start + n_half : end + n_half] = dn

    del (
        growth_noise_half,
        fcf_factor,
        fcf_pos,
        fcf_neg,
        inv_wacc,
        inv_pos,
        inv_neg,
        sqrt_inv_wacc,
        sqrt_pos,
        sqrt_neg,
        r_p,
        r_n,
        acc_p,
        acc_n,
        dv_p,
        dv_n,
        tmp,
    )

    # Terminal value (Gordon Growth Model) on the STEADY-STATE FCF — the same
    # normalization as dcf._terminal_fcf, vectorized per path: maintenance
    # anchor = min(da_pct, capex_pct) so acquisition-intangible amortization
    # (AMD/Xilinx: GAAP D&A 12.3% vs real capex 2.5%) can't masquerade as
    # perpetual reinvestment, and terminal ΔNWC uses the growth-scaled seed
    # when available. After the recurrence loop above, pv_term_disc already
    # equals 1 / (1 + wacc) ** (n_years - offset) for both mid-year conventions.
    terminal_anchor = min(da_pct, inputs.capex_pct_revenue)
    terminal_nwc_pct = (
        inputs.terminal_nwc_pct_revenue
        if inputs.terminal_nwc_pct_revenue is not None
        else inputs.nwc_pct_revenue
    )
    terminal_fcf = terminal_rev * (
        (sim_margin - terminal_anchor) * one_minus_tax
        - terminal_anchor * sim_tgr
        - terminal_nwc_pct
    )

    # Enterprise value → equity value → implied price (in-place on pv_term_disc)
    pv_term_disc *= terminal_fcf * (1.0 + sim_tgr) / (sim_wacc - sim_tgr)
    pv_term_disc += pv_fcf_total
    pv_term_disc -= inputs.net_debt
    pv_term_disc /= inputs.shares_outstanding
    implied_prices = pv_term_disc

    # A non-positive steady-state terminal FCF capitalizes a trough into a
    # perpetual negative value — calculate_dcf raises for it (BUG-074); the
    # vectorized analogue drops those paths so they count as invalid sims.
    implied_prices[~(terminal_fcf > 0.0)] = -np.inf

    # --- Filter valid prices (IQR-based outlier removal) ---
    # Step 1: keep only positive prices. The threshold matches the 2-decimal
    # output rounding: a price in (0, 0.005) would round to $0.00 yet count
    # as a "valid positive simulation".
    positive_mask = implied_prices >= 0.005
    positive_prices = implied_prices[positive_mask]

    if len(positive_prices) < 100:
        raise ValueError(
            f"Only {len(positive_prices)} positive simulations out of {n_simulations}. "
            "Try widening assumptions or increasing n_simulations."
        )

    # Step 2: IQR-based outlier fence (Tukey's far fence, 3×IQR).
    # Removes extreme tails caused by near-zero WACC-TGR spreads while
    # preserving the realistic spread of the distribution. positive_prices is a
    # fresh copy so overwrite_input=True avoids a duplicate partition buffer.
    q1_val, q3_val = np.percentile(positive_prices, (25, 75), overwrite_input=True)
    q1 = float(q1_val)
    q3 = float(q3_val)
    iqr = q3 - q1
    lower_fence = q1 - 3.0 * iqr
    upper_fence = q3 + 3.0 * iqr
    valid_mask = positive_mask & (implied_prices >= lower_fence) & (implied_prices <= upper_fence)
    valid_prices = implied_prices[valid_mask]

    if len(valid_prices) < 100:
        raise ValueError(
            f"Only {len(valid_prices)} valid simulations out of {n_simulations} "
            f"after outlier removal (IQR fence: ${lower_fence:,.0f}–${upper_fence:,.0f}). "
            "Try widening assumptions or increasing n_simulations."
        )

    valid_prices.sort()
    rounded_prices = np.round(valid_prices, 2)
    prices_list: list[float] = rounded_prices.tolist()

    # --- Statistics (direct sorted percentiles, NumPy mean/std/histogram) ---
    percentiles = _sorted_percentiles(valid_prices)

    mean_price = float(np.mean(valid_prices))
    std_price = float(np.std(valid_prices, ddof=1)) if len(valid_prices) > 1 else 0.0

    # Histogram via NumPy
    counts_arr, edges_arr = np.histogram(valid_prices, bins=n_bins)

    # Current price percentile — midpoint tie convention, compared at the
    # 2-decimal precision the result contract publishes (see _percentile_rank).
    current_pct = _percentile_rank(rounded_prices, round(current_price, 2))

    return MonteCarloResult(
        implied_prices=prices_list,
        percentiles=percentiles,
        mean=round(mean_price, 2),
        std=round(std_price, 2),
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
