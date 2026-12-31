"""Regression tests for yfinance's single-ticker MultiIndex output."""

import importlib.util
from pathlib import Path

import pandas as pd
import pytest


PRICE_DATA_PATH = Path(__file__).resolve().parents[1] / "finrobot" / "functional" / "price_data.py"
_spec = importlib.util.spec_from_file_location("finrobot_price_data_under_test", PRICE_DATA_PATH)
price_data = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(price_data)


def test_normalizes_price_ticker_column_order():
    columns = pd.MultiIndex.from_product(
        [["Open", "High", "Low", "Close", "Volume"], ["AAPL"]]
    )
    downloaded = pd.DataFrame([[1, 2, 0.5, 1.5, 100]], columns=columns)

    result = price_data.normalize_yfinance_price_data(downloaded, "AAPL")

    assert result.columns.tolist() == ["Open", "High", "Low", "Close", "Volume"]
    assert result.iloc[0]["Close"] == 1.5


def test_normalizes_ticker_price_column_order():
    columns = pd.MultiIndex.from_product(
        [["AAPL"], ["Open", "High", "Low", "Close", "Volume"]]
    )
    downloaded = pd.DataFrame([[1, 2, 0.5, 1.5, 100]], columns=columns)

    result = price_data.normalize_yfinance_price_data(downloaded, "AAPL")

    assert result.columns.tolist() == ["Open", "High", "Low", "Close", "Volume"]


def test_empty_history_has_actionable_error():
    with pytest.raises(ValueError, match="No historical price data"):
        price_data.normalize_yfinance_price_data(pd.DataFrame(), "AAPL")
