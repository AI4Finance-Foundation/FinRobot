"""ReportAnalysisUtils.get_key_data feeds the "Key data" table of the annual report."""

import importlib.util
import os
import sys
import types

import pandas as pd
import pytest

AUTOGEN_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


class _YFinance:
    @staticmethod
    def get_stock_data(symbol, start, end):
        return pd.DataFrame(
            {
                "High": [110.0, 150.0, 130.0],
                "Low": [90.0, 120.0, 105.0],
                "Close": [100.0, 140.0, 120.0],
                "Volume": [1e6, 2e6, 3e6],
            },
            index=pd.to_datetime(["2025-06-02", "2025-08-01", "2025-10-30"]),
        )

    @staticmethod
    def get_stock_info(symbol):
        return {"currency": "USD"}

    @staticmethod
    def get_analyst_recommendations(symbol):
        return "buy", 10


class _FMP:
    market_cap = 3.9e12
    bvps = 4.0

    @staticmethod
    def get_target_price(symbol, date):
        return "200 - 350 (md. 300)"

    @classmethod
    def get_historical_market_cap(cls, symbol, date):
        return cls.market_cap

    @classmethod
    def get_historical_bvps(cls, symbol, date):
        return cls.bvps


@pytest.fixture
def analyzer(monkeypatch):
    # Load analyzer.py alone: the finrobot packages import every provider SDK.
    data_source = types.ModuleType("finrobot.data_source")
    data_source.YFinanceUtils = _YFinance
    data_source.FMPUtils = _FMP
    data_source.SECUtils = object
    monkeypatch.setitem(sys.modules, "finrobot.data_source", data_source)
    functional = types.ModuleType("finrobot.functional")
    functional.__path__ = [os.path.join(AUTOGEN_ROOT, "finrobot", "functional")]
    monkeypatch.setitem(sys.modules, "finrobot.functional", functional)
    monkeypatch.syspath_prepend(AUTOGEN_ROOT)

    spec = importlib.util.spec_from_file_location(
        "finrobot.functional.analyzer", os.path.join(functional.__path__[0], "analyzer.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_52_week_range_spans_lowest_low_to_highest_high(analyzer):
    data = analyzer.ReportAnalysisUtils.get_key_data("AAPL", "2025-10-31")
    assert data["52 Week Price Range (USD)"] == "90.00 - 150.00"


def test_key_data_formats_available_figures(analyzer):
    data = analyzer.ReportAnalysisUtils.get_key_data("AAPL", "2025-10-31")
    assert data["Market Cap (USDmn)"] == "3900000.00"
    assert data["BVPS (USD)"] == "4.00"


def test_missing_figures_are_shown_as_na(analyzer, monkeypatch):
    # FMPUtils returns a message instead of a number when it has no figure
    monkeypatch.setattr(_FMP, "market_cap", "Failed to retrieve data: 402")
    monkeypatch.setattr(_FMP, "bvps", "No data available")
    data = analyzer.ReportAnalysisUtils.get_key_data("AAPL", "2025-10-31")
    assert data["Market Cap (USDmn)"] == "N/A"
    assert data["BVPS (USD)"] == "N/A"
