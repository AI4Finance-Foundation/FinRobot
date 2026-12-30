"""Forecast columns must follow the latest reported fiscal year.

These tests run ``generate_financial_analysis.main`` with the FMP calls
replaced by local stubs, so nothing leaves the machine.
"""

import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

import generate_financial_analysis as gfa


def _income_statement(years):
    """Income statement rows, newest first, with revenue 100, 110, 121, ..."""
    rows = []
    for i, year in enumerate(sorted(years)):
        revenue = round(100 * 1.1**i, 6)
        rows.append(
            {
                "date": f"{year}-12-31",
                "year": year,
                "revenue": revenue,
                "costOfRevenue": revenue * 0.4,
                "sellingGeneralAndAdministrativeExpenses": revenue * 0.1,
                "ebitda": revenue * 0.5,
                "eps": 1.0 + i,
            }
        )
    return pd.DataFrame(rows[::-1])


def _run(monkeypatch, tmp_path, years, extra_args=()):
    config = tmp_path / "config.ini"
    config.write_text("[API_KEYS]\nfmp_api_key = test-key\n")
    for name in ("ADANOS_API_KEY", "ALPHAVANTAGE_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setattr(
        gfa,
        "get_comprehensive_financial_data",
        lambda **kwargs: {
            "income_statement": _income_statement(years),
            "balance_sheet": None,
            "cash_flow": None,
            "ratios": None,
            "key_metrics": None,
        },
    )
    monkeypatch.setattr(gfa, "get_company_news", lambda **kwargs: [])

    out_dir = tmp_path / "out"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "generate_financial_analysis.py",
            "--company-ticker",
            "TEST",
            "--company-name",
            "Test Co",
            "--config-file",
            str(config),
            "--output-dir",
            str(out_dir),
            *extra_args,
        ],
    )
    gfa.main()
    return pd.read_csv(out_dir / "financial_metrics_and_forecasts.csv")


@pytest.mark.parametrize(
    "years, expected_forecast",
    [
        ([2022, 2023, 2024], ["2025E", "2026E", "2027E"]),
        ([2023, 2024, 2025], ["2026E", "2027E", "2028E"]),
        ([2024, 2025, 2026], ["2027E", "2028E", "2029E"]),
    ],
)
def test_forecast_years_follow_the_latest_actual_year(monkeypatch, tmp_path, years, expected_forecast):
    df = _run(monkeypatch, tmp_path, years)

    actual = [f"{y}A" for y in years]
    assert list(df.columns) == ["metrics", *actual, *expected_forecast, "CAGR"]


def test_growth_flags_apply_to_forecast_years_in_order(monkeypatch, tmp_path):
    # Latest actual revenue (2025A) is 100 * 1.1**2 = 121.
    df = _run(
        monkeypatch,
        tmp_path,
        [2023, 2024, 2025],
        ["--revenue-growth-2025", "0.10", "--revenue-growth-2026", "0.20", "--revenue-growth-2027", "-0.05"],
    )
    revenue = df.loc[df["metrics"] == "Revenue"].iloc[0]
    growth = df.loc[df["metrics"] == "Revenue Growth"].iloc[0]

    # The CSV mixes numbers and percent strings, so columns load as text.
    assert float(revenue["2026E"]) == pytest.approx(133.1)  # 121 * 1.10
    assert float(revenue["2027E"]) == pytest.approx(159.72)  # 133.1 * 1.20
    assert float(revenue["2028E"]) == pytest.approx(151.73)  # 159.72 * 0.95, rounded to cents
    assert [growth["2026E"], growth["2027E"], growth["2028E"]] == ["10.0%", "20.0%", "-5.0%"]


def test_help_lists_the_forecast_flags(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["generate_financial_analysis.py", "--help"])
    with pytest.raises(SystemExit) as exc:
        gfa.main()
    assert exc.value.code == 0
    assert "--revenue-growth-2025" in capsys.readouterr().out
