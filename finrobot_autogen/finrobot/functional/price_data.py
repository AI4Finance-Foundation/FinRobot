"""Shape normalization for historical price frames returned by yfinance."""

import pandas as pd


def normalize_yfinance_price_data(data: pd.DataFrame, ticker_symbol: str) -> pd.DataFrame:
    """Normalize yfinance's single-ticker output for Backtrader's OHLC feed."""
    if data is None or data.empty:
        raise ValueError(
            f"No historical price data returned for {ticker_symbol}. "
            "Check the ticker and date range."
        )
    if isinstance(data.columns, pd.MultiIndex):
        ticker = ticker_symbol.upper()
        for level in range(data.columns.nlevels):
            values = data.columns.get_level_values(level).astype(str)
            matches = [value for value in values.unique() if value.upper() == ticker]
            if matches:
                data = data.xs(matches[0], axis=1, level=level)
                break
        else:
            if (
                data.columns.nlevels == 2
                and len(data.columns.get_level_values(1).unique()) == 1
            ):
                data.columns = data.columns.get_level_values(0)
            elif (
                data.columns.nlevels == 2
                and len(data.columns.get_level_values(0).unique()) == 1
            ):
                data.columns = data.columns.get_level_values(1)
            else:
                raise ValueError(
                    f"Downloaded price columns do not contain {ticker_symbol}."
                )

    standard_names = {
        "open": "Open",
        "high": "High",
        "low": "Low",
        "close": "Close",
        "volume": "Volume",
    }
    data = data.rename(
        columns={
            column: standard_names.get(str(column).lower(), column)
            for column in data.columns
        }
    )
    missing = [name for name in standard_names.values() if name not in data.columns]
    if missing:
        raise ValueError(
            f"Historical price data for {ticker_symbol} is missing: {', '.join(missing)}."
        )
    return data
