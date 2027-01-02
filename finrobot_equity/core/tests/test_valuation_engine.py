#!/usr/bin/env python
# coding: utf-8
"""Regression tests for ValuationEngine and report valuation inputs (issue #137)."""

import math
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from modules.html_renderer import format_valuation_breakdown_html as format_html_standard
from modules.html_template_professional import (
    format_valuation_breakdown_html as format_html_professional,
)
from modules.valuation_engine import (
    ValuationEngine,
    build_peer_data_from_ev_ebitda_frame,
    extract_net_debt_from_balance_sheet,
    prepare_valuation_inputs,
)


def _sample_analysis():
    return pd.DataFrame(
        {
            "metrics": ["EBITDA"],
            "2024A": [100.0],
            "2025A": [110.0],
            "2026E": [200.0],
            "CAGR": ["N/A"],
        }
    )


def _sample_peers():
    return pd.DataFrame(
        {
            "year": [2024, 2025],
            "AAA": [10.0, 11.0],
            "BBB": [12.0, 13.0],
        }
    )


def test_peer_comparison_accepts_pivoted_dataframe_and_uses_latest_non_null():
    peers = pd.DataFrame(
        {
            "year": [2024, 2025],
            "AAA": [10.0, 11.0],
            "BBB": [12.0, 13.0],
            "CCC": [9.0, np.nan],  # latest non-null is 2024 -> 9.0
        }
    )
    engine = ValuationEngine(
        {
            "analysis": _sample_analysis(),
            "current_price": 10.0,
            "shares_outstanding": 100.0,
            "net_debt": 60.0,
        },
        {"ev_ebitda": peers},
    )

    result = engine.calculate_peer_comparison_valuation()

    # Latest actual EBITDA is 2025A = 110.0
    # Peer multiples: AAA=11, BBB=13, CCC=9 -> avg=11, min=9, max=13
    assert result.confidence == pytest.approx(0.6)
    assert result.target_price == pytest.approx((110.0 * 11.0 - 60.0) / 100.0)
    assert result.low_estimate == pytest.approx((110.0 * 9.0 - 60.0) / 100.0)
    assert result.high_estimate == pytest.approx((110.0 * 13.0 - 60.0) / 100.0)
    assert result.assumptions["Number of Peers"] == 3
    assert result.assumptions["Net Debt"] == pytest.approx(60.0)
    assert result.assumptions["Shares Outstanding"] == pytest.approx(100.0)


def test_ev_ebitda_uses_latest_actual_year_and_historical_key_metrics():
    key_metrics = pd.DataFrame(
        {
            "year": [2024, 2025],
            "enterpriseValueOverEBITDA": [14.0, 16.0],
        }
    )
    engine = ValuationEngine(
        {
            "analysis": _sample_analysis(),
            "key_metrics": key_metrics,
            "current_price": 10.0,
            "shares_outstanding": 100.0,
            "net_debt": 60.0,
        }
    )

    result = engine.calculate_ev_ebitda_valuation()

    # Latest actual EBITDA is 2025A = 110.0 (not 2026E = 200.0)
    # Historical multiples [14, 16]: mean = 15.0, sample std = sqrt(2)
    std = math.sqrt(2.0)
    assert result.assumptions["EBITDA"] == pytest.approx(110.0)
    assert result.assumptions["EBITDA Year"] == "2025A"
    assert result.assumptions["Historical Avg Multiple"] == pytest.approx(15.0)
    assert "Default Multiple" not in result.assumptions
    assert result.target_price == pytest.approx((110.0 * 15.0 - 60.0) / 100.0)
    assert result.low_estimate == pytest.approx((110.0 * (15.0 - std) - 60.0) / 100.0)
    assert result.high_estimate == pytest.approx((110.0 * (15.0 + std) - 60.0) / 100.0)


def test_ev_ebitda_labels_default_multiple_honestly_when_key_metrics_missing():
    engine = ValuationEngine(
        {
            "analysis": _sample_analysis(),
            "current_price": 10.0,
            "shares_outstanding": 100.0,
            "net_debt": 60.0,
        }
    )

    result = engine.calculate_ev_ebitda_valuation()

    assert result.assumptions["EBITDA"] == pytest.approx(110.0)
    assert result.assumptions["EBITDA Year"] == "2025A"
    assert result.assumptions["Default Multiple"] == pytest.approx(12.0)
    assert "Historical Avg Multiple" not in result.assumptions
    assert result.target_price == pytest.approx((110.0 * 12.0 - 60.0) / 100.0)
    assert result.low_estimate == pytest.approx((110.0 * 9.0 - 60.0) / 100.0)
    assert result.high_estimate == pytest.approx((110.0 * 15.0 - 60.0) / 100.0)


def test_dcf_recomputes_full_model_at_wacc_plus_minus_1pct():
    engine = ValuationEngine(
        {
            "free_cash_flow": 120.0,
            "current_price": 10.0,
            "shares_outstanding": 100.0,
            "net_debt": 120.0,
        }
    )

    result = engine.calculate_dcf_valuation(
        {
            "growth_rate_1_5": 0.0,
            "growth_rate_6_10": 0.0,
            "terminal_growth": 0.0,
            "wacc": 0.10,
            "projection_years": 10,
        }
    )

    # Flat perpetuity of 120: EV(r) = 120 / r, net_debt fixed at 120, 100 shares
    assert result.target_price == pytest.approx((120.0 / 0.10 - 120.0) / 100.0)
    assert result.low_estimate == pytest.approx((120.0 / 0.11 - 120.0) / 100.0)
    assert result.high_estimate == pytest.approx((120.0 / 0.09 - 120.0) / 100.0)
    assert result.assumptions["Net Debt"] == pytest.approx(120.0)
    assert result.assumptions["Shares Outstanding"] == pytest.approx(100.0)


def test_skips_all_methods_when_net_debt_missing():
    engine = ValuationEngine(
        {
            "analysis": _sample_analysis(),
            "current_price": 10.0,
            "shares_outstanding": 100.0,
        },
        {"ev_ebitda": _sample_peers()},
    )

    ev = engine.calculate_ev_ebitda_valuation()
    peer = engine.calculate_peer_comparison_valuation()
    dcf = engine.calculate_dcf_valuation(
        {"growth_rate_1_5": 0.0, "growth_rate_6_10": 0.0, "terminal_growth": 0.0, "wacc": 0.10}
    )
    synthesis = engine.synthesize_valuation()

    for res in (ev, peer, dcf):
        assert res.target_price == 0.0
        assert res.confidence == 0.0
    assert synthesis["target_price"] == 0
    assert synthesis["methods_used"] == 0


def test_skips_all_methods_when_shares_outstanding_missing():
    engine = ValuationEngine(
        {
            "analysis": _sample_analysis(),
            "current_price": 10.0,
            "net_debt": 60.0,
        },
        {"ev_ebitda": _sample_peers()},
    )

    ev = engine.calculate_ev_ebitda_valuation()
    peer = engine.calculate_peer_comparison_valuation()
    dcf = engine.calculate_dcf_valuation()
    synthesis = engine.synthesize_valuation()

    for res in (ev, peer, dcf):
        assert res.target_price == 0.0
        assert res.confidence == 0.0
    assert synthesis["target_price"] == 0
    assert synthesis["methods_used"] == 0


def test_uses_balance_sheet_net_debt_including_net_cash_and_zero():
    # Net cash (negative net debt) increases equity value above EV
    balance_sheet_net_cash = pd.DataFrame(
        {
            "date": ["2024-12-31", "2025-12-31"],
            "totalDebt": [100.0, 80.0],
            "cashAndShortTermInvestments": [50.0, 130.0],
        }
    )
    engine = ValuationEngine(
        {
            "analysis": _sample_analysis(),
            "balance_sheet": balance_sheet_net_cash,
            "current_price": 10.0,
            "shares_outstanding": 100.0,
        }
    )

    result = engine.calculate_ev_ebitda_valuation(target_multiple=10.0)
    # 2025A EBITDA=110, EV=1100, net_debt = 80 - 130 = -50 -> equity = 1150 -> $11.50
    assert result.assumptions["Net Debt"] == pytest.approx(-50.0)
    assert result.target_price == pytest.approx(11.50)

    # Zero net debt must not be treated as missing
    engine_zero = ValuationEngine(
        {
            "analysis": _sample_analysis(),
            "net_debt": 0.0,
            "current_price": 10.0,
            "shares_outstanding": 100.0,
        }
    )
    result_zero = engine_zero.calculate_ev_ebitda_valuation(target_multiple=10.0)
    assert result_zero.assumptions["Net Debt"] == pytest.approx(0.0)
    assert result_zero.target_price == pytest.approx(11.00)


@pytest.mark.parametrize("formatter", [format_html_standard, format_html_professional])
def test_html_valuation_table_shows_net_debt_shares_and_handles_negative_net_debt(formatter):
    valuation_data = {
        "methods": [
            {
                "method": "EV/EBITDA",
                "target_price": 11.50,
                "low_estimate": 8.20,
                "high_estimate": 14.80,
                "confidence": 0.7,
                "assumptions": {
                    "EBITDA": 110e9,
                    "EBITDA Year": "2025A",
                    "Target Multiple": 12.0,
                    "Default Multiple": 12.0,
                    "Net Debt": -50e9,
                    "Shares Outstanding": 10e9,
                },
            }
        ],
        "synthesis": {
            "target_price": 11.50,
            "range": (8.20, 14.80),
            "upside": 15.0,
        },
    }

    html = formatter(valuation_data)

    assert "Default Multiple" in html
    assert "Net Debt" in html
    assert "Shares Outstanding" in html
    assert "-$50.00B" in html
    assert "%" not in html.split("Net Debt")[1].split(";")[0]


def test_build_peer_data_handles_year_index_unsorted_rows_exclusions_and_negative_multiples():
    # Year as index (matching create_equity_report after chart generation), unsorted order,
    # subject ticker included, and a negative (N/M) latest multiple.
    peers = pd.DataFrame(
        {
            "AAA": [11.0, 10.0],
            "BBB": [np.nan, 12.0],
            "NEG": [-4.0, 15.0],  # latest (2025) is negative -> N/M -> excluded
            "SELF": [20.0, 18.0],
        },
        index=pd.Index([2025, 2024], name="year"),
    )

    result = build_peer_data_from_ev_ebitda_frame(peers, exclude_ticker="self")

    assert result == {
        "AAA": {"ev_ebitda": 11.0},
        "BBB": {"ev_ebitda": 12.0},
    }


def test_extract_net_debt_supports_direct_net_debt_component_fallback_and_missing():
    # Direct netDebt takes precedence and picks latest date even when rows are ascending
    bs_direct = pd.DataFrame(
        {
            "date": ["2024-12-31", "2025-12-31"],
            "netDebt": [40.0, 25.0],
            "totalDebt": [100.0, 90.0],
            "cashAndCashEquivalents": [60.0, 65.0],
        }
    )
    assert extract_net_debt_from_balance_sheet(bs_direct) == pytest.approx(25.0)

    # Fallback to longTermDebt + shortTermDebt - cashAndCashEquivalents
    bs_components = pd.DataFrame(
        {
            "year": [2024, 2025],
            "longTermDebt": [70.0, 80.0],
            "shortTermDebt": [10.0, 20.0],
            "cashAndCashEquivalents": [30.0, 35.0],
        }
    )
    assert extract_net_debt_from_balance_sheet(bs_components) == pytest.approx(65.0)

    # Missing cash (only totalDebt present) -> returns None rather than assuming cash = 0
    bs_incomplete = pd.DataFrame({"date": ["2025-12-31"], "totalDebt": [98e9]})
    assert extract_net_debt_from_balance_sheet(bs_incomplete) is None


def test_ev_ebitda_handles_single_key_metrics_row_stable_alias_and_descending_actuals():
    # Descending actual columns (as produced by extract_historical_metrics_from_api_data)
    analysis_desc = pd.DataFrame(
        {"metrics": ["EBITDA"], "2025A": [110.0], "2024A": [100.0]}
    )
    # Single-row key_metrics using FMP stable column name (evToEBITDA) where std() is NaN
    km_single = pd.DataFrame({"year": [2025], "evToEBITDA": [15.0]})
    engine = ValuationEngine(
        {
            "analysis": analysis_desc,
            "key_metrics": km_single,
            "shares_outstanding": 100.0,
            "net_debt": 50.0,
        }
    )

    result = engine.calculate_ev_ebitda_valuation()

    expected = (110.0 * 15.0 - 50.0) / 100.0
    assert result.assumptions["EBITDA Year"] == "2025A"
    assert result.assumptions["Historical Avg Multiple"] == pytest.approx(15.0)
    assert result.target_price == pytest.approx(expected)
    assert result.low_estimate == pytest.approx(expected)
    assert result.high_estimate == pytest.approx(expected)


def test_dcf_guards_wacc_near_or_below_terminal_growth():
    base_data = {"free_cash_flow": 120.0, "shares_outstanding": 100.0, "net_debt": 0.0}

    # wacc <= terminal_growth -> skipped cleanly
    skipped = ValuationEngine(base_data).calculate_dcf_valuation(
        {"wacc": 0.025, "terminal_growth": 0.025}
    )
    assert skipped.target_price == 0.0
    assert skipped.confidence == 0.0

    # wacc - 0.01 <= terminal_growth -> finite high_estimate strictly above target_price
    near = ValuationEngine(base_data).calculate_dcf_valuation(
        {"growth_rate_1_5": 0.0, "growth_rate_6_10": 0.0, "wacc": 0.03, "terminal_growth": 0.025}
    )
    assert math.isfinite(near.high_estimate)
    assert near.low_estimate < near.target_price < near.high_estimate


def test_prepare_valuation_inputs_wires_csvs_and_never_defaults_shares_to_1e9(tmp_path):
    pd.DataFrame(
        {"date": ["2025-12-31"], "totalDebt": [100.0], "cashAndShortTermInvestments": [40.0]}
    ).to_csv(tmp_path / "balance_sheet_raw_data.csv", index=False)
    pd.DataFrame({"year": [2024, 2025], "evToEBITDA": [14.0, 16.0]}).to_csv(
        tmp_path / "key_metrics_raw_data.csv", index=False
    )

    peers = pd.DataFrame(
        {"year": [2024, 2025], "AAA": [10.0, 11.0], "BBB": [12.0, 13.0], "TGT": [20.0, 22.0]}
    )

    fin_data, peer_data = prepare_valuation_inputs(
        analysis_df=_sample_analysis(),
        share_price="$10.00",
        auto_fetched_metrics={"shares_outstanding": 100.0},
        peer_ev_ebitda_df=peers,
        analysis_dir=str(tmp_path),
        company_ticker="TGT",
    )

    assert peer_data == {"AAA": {"ev_ebitda": 11.0}, "BBB": {"ev_ebitda": 13.0}}
    assert fin_data["net_debt"] == pytest.approx(60.0)
    assert "key_metrics" in fin_data

    engine = ValuationEngine(fin_data, peer_data)
    ev = engine.calculate_ev_ebitda_valuation()
    peer = engine.calculate_peer_comparison_valuation()
    dcf = engine.calculate_dcf_valuation(
        {"growth_rate_1_5": 0.0, "growth_rate_6_10": 0.0, "terminal_growth": 0.0, "wacc": 0.10}
    )
    synthesis = engine.synthesize_valuation()

    assert ev.target_price == pytest.approx((110.0 * 15.0 - 60.0) / 100.0)
    assert peer.target_price == pytest.approx((110.0 * 12.0 - 60.0) / 100.0)
    # DCF falls back to 60% of 2025A EBITDA (66.0), flat perpetuity at 10% -> EV=660, equity=600 -> $6.00
    assert dcf.target_price == pytest.approx((66.0 / 0.10 - 60.0) / 100.0)
    assert dcf.assumptions["FCF Source"] == "60% of EBITDA (2025A)"
    assert synthesis["methods_used"] == 3

    # Missing share count (no 1e9 placeholder) -> all methods skipped
    fin_no_shares, peer_no_shares = prepare_valuation_inputs(
        analysis_df=_sample_analysis(),
        share_price="$10.00",
        auto_fetched_metrics={},
        peer_ev_ebitda_df=peers,
        analysis_dir=str(tmp_path),
        company_ticker="TGT",
    )
    assert fin_no_shares["shares_outstanding"] is None
    engine_no_shares = ValuationEngine(fin_no_shares, peer_no_shares)
    assert engine_no_shares.synthesize_valuation()["methods_used"] == 0


def test_review_edge_cases_cwd_dir_float_years_partial_skip_and_nan_wacc(tmp_path, monkeypatch):
    # 1. Empty analysis_dir (CWD-relative bare filename) still loads sibling CSVs
    pd.DataFrame({"date": ["2025-12-31"], "netDebt": [25.0]}).to_csv(
        tmp_path / "balance_sheet_raw_data.csv", index=False
    )
    pd.DataFrame({"year": [2025], "evToEBITDA": [14.0]}).to_csv(
        tmp_path / "key_metrics_raw_data.csv", index=False
    )
    monkeypatch.chdir(tmp_path)
    fin_cwd, _ = prepare_valuation_inputs(
        analysis_df=_sample_analysis(),
        share_price=10.0,
        auto_fetched_metrics={"shares_outstanding": 100.0},
        analysis_dir="",
    )
    assert fin_cwd["net_debt"] == pytest.approx(25.0)
    assert "key_metrics" in fin_cwd

    # 2. Float year labels (e.g. "2024.0" from CSV with NaN years) sort before 2025
    peers_float_year = pd.DataFrame({"year": ["2024.0", "2025"], "AAA": [10.0, 15.0]})
    assert build_peer_data_from_ev_ebitda_frame(peers_float_year) == {"AAA": {"ev_ebitda": 15.0}}

    # 3. Skipping one method (e.g., Peer Comparison with no peers) still lets synthesize run the rest
    engine = ValuationEngine(
        {"analysis": _sample_analysis(), "shares_outstanding": 100.0, "net_debt": 60.0}
    )
    peer_skipped = engine.calculate_peer_comparison_valuation()
    assert peer_skipped.confidence == 0.0
    synth = engine.synthesize_valuation()
    assert synth["methods_used"] == 2  # EV/EBITDA + DCF

    # 4. NaN WACC skips cleanly; string WACC parses cleanly without crashing description
    dcf_nan = ValuationEngine(
        {"free_cash_flow": 120.0, "shares_outstanding": 100.0, "net_debt": 0.0}
    ).calculate_dcf_valuation({"wacc": float("nan")})
    assert dcf_nan.target_price == 0.0 and dcf_nan.confidence == 0.0

    dcf_str = ValuationEngine(
        {"free_cash_flow": 120.0, "shares_outstanding": 100.0, "net_debt": 120.0}
    ).calculate_dcf_valuation(
        {"growth_rate_1_5": 0.0, "growth_rate_6_10": 0.0, "terminal_growth": 0.0, "wacc": "0.10"}
    )
    assert dcf_str.target_price == pytest.approx(10.80)
    assert "10.0% WACC" in dcf_str.description

