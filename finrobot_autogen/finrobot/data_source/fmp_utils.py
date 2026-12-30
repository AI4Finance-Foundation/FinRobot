import os
import requests
import numpy as np
import pandas as pd
from datetime import datetime, timedelta
from ..utils import decorate_all_methods, get_next_weekday

# from finrobot.utils import decorate_all_methods, get_next_weekday
from functools import wraps
from typing import Annotated, List

# FMP retired the /api/v3 and /api/v4 endpoint families for accounts created after
# 2025-08-31 (403 "Legacy Endpoint" even with a valid key). Everything here uses
# the /stable host, where the symbol is a ?symbol= query parameter.
FMP_BASE_URL = "https://financialmodelingprep.com/stable"
_FMP_TIMEOUT = 30
# sec-filings-search returns every form type (8-K, Form 4, ...); page through a
# window until a 10-K turns up.
_SEC_PAGE_LIMIT = 100
_SEC_MAX_PAGES = 10


def _fmp_get(path: str, **params) -> requests.Response:
    params["apikey"] = fmp_api_key
    return requests.get(f"{FMP_BASE_URL}/{path}", params=params, timeout=_FMP_TIMEOUT)


def _fmp_json(path: str, **params):
    response = _fmp_get(path, **params)
    response.raise_for_status()
    return response.json()


def _find_10k(ticker_symbol: str, start: str, end: str):
    """Most recent 10-K filed between start and end (yyyy-mm-dd), or None."""
    for page in range(_SEC_MAX_PAGES):
        filings = _fmp_json(
            "sec-filings-search/symbol",
            symbol=ticker_symbol, page=page, limit=_SEC_PAGE_LIMIT, **{"from": start, "to": end},
        )
        if not filings:
            return None
        ten_ks = [f for f in filings if str(f.get("formType", "")).upper() == "10-K"]
        if ten_ks:
            return max(ten_ks, key=lambda f: f.get("filingDate", ""))
        if len(filings) < _SEC_PAGE_LIMIT:
            return None
    return None


def _revenue_growth(income_data, year_offset, missing):
    """Growth over the previous fiscal year. Statements are newest first, so that is the next row."""
    if year_offset + 1 >= len(income_data):
        return missing
    current_row, previous_row = income_data[year_offset], income_data[year_offset + 1]
    year, previous_year = current_row.get("fiscalYear"), previous_row.get("fiscalYear")
    if year and previous_year and int(year) - int(previous_year) != 1:
        return missing
    revenue, previous = current_row.get("revenue"), previous_row.get("revenue")
    if revenue is None or not previous:
        return missing
    return "{}%".format(round((revenue - previous) / previous * 100, 1))


def init_fmp_api(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        global fmp_api_key
        if os.environ.get("FMP_API_KEY") is None:
            print("Please set the environment variable FMP_API_KEY to use the FMP API.")
            return None
        else:
            fmp_api_key = os.environ["FMP_API_KEY"]
            print("FMP api key found successfully.")
            return func(*args, **kwargs)

    return wrapper


@decorate_all_methods(init_fmp_api)
class FMPUtils:

    def get_target_price(
        ticker_symbol: Annotated[str, "ticker symbol"],
        date: Annotated[str, "date of the target price, should be 'yyyy-mm-dd'"],
    ) -> str:
        """Get the analyst target price range (low - high, median) for a given stock.

        Uses the stable /price-target-consensus endpoint. The legacy per-analyst
        v4 feed this replaced was filtered to +/-999 days of ``date``, so it was
        effectively a consensus over all targets as well.
        """
        response = _fmp_get("price-target-consensus", symbol=ticker_symbol)
        if response.status_code != 200:
            return f"Failed to retrieve data: {response.status_code}"

        data = response.json()
        if not data:
            return "N/A"
        consensus = data[0]
        low, high, median = (consensus.get(k) for k in ("targetLow", "targetHigh", "targetMedian"))
        if low is None or high is None:
            return "N/A"
        return f"{low} - {high} (md. {median})"

    def get_sec_report(
        ticker_symbol: Annotated[str, "ticker symbol"],
        fyear: Annotated[
            str,
            "year of the 10-K report, should be 'yyyy' or 'latest'. Default to 'latest'",
        ] = "latest",
    ) -> str:
        """Get the url and filing date of the 10-K report for a given stock and year"""

        try:
            filing = None
            if fyear == "latest":
                # A 10-K is filed every year, so look back one year at a time.
                end = datetime.now()
                for _ in range(3):
                    start = end - timedelta(days=365)
                    filing = _find_10k(ticker_symbol, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"))
                    if filing:
                        break
                    end = start - timedelta(days=1)
            else:
                filing = _find_10k(ticker_symbol, f"{fyear}-01-01", f"{fyear}-12-31")
        except requests.exceptions.HTTPError as e:
            return f"Failed to retrieve data: {e.response.status_code}"

        if filing is None:
            return f"No 10-K filing found for {ticker_symbol} ({fyear})"
        # stable fixed v3's "fillingDate" typo
        filing_url = filing.get("finalLink") or filing.get("link")
        filing_date = filing.get("filingDate", "")[:10]
        return f"Link: {filing_url}\nFiling Date: {filing_date}"

    def get_historical_market_cap(
        ticker_symbol: Annotated[str, "ticker symbol"],
        date: Annotated[str, "date of the market cap, should be 'yyyy-mm-dd'"],
    ) -> str:
        """Get the historical market capitalization for a given stock on a given date"""
        date = get_next_weekday(date).strftime("%Y-%m-%d")
        response = _fmp_get(
            "historical-market-capitalization",
            symbol=ticker_symbol, limit=100, **{"from": date, "to": date},
        )
        if response.status_code != 200:
            return f"Failed to retrieve data: {response.status_code}"
        data = response.json()
        if not data:
            return f"No market cap data for {ticker_symbol} on {date}"
        return data[0]["marketCap"]

    def get_historical_bvps(
        ticker_symbol: Annotated[str, "ticker symbol"],
        target_date: Annotated[str, "date of the BVPS, should be 'yyyy-mm-dd'"],
    ) -> str:
        """Get the book value per share of the last fiscal year that ended on or before a given date"""
        # Stable reports bookValuePerShare under ratios (legacy v3 had it in key-metrics)
        data = _fmp_get("ratios", symbol=ticker_symbol, limit=40).json()

        if not data:
            return "No data available"

        # A later fiscal year was not known yet on target_date
        cutoff = datetime.strptime(target_date, "%Y-%m-%d")
        past_data = [entry for entry in data if datetime.strptime(entry["date"], "%Y-%m-%d") <= cutoff]
        if not past_data:
            return f"No BVPS data on or before {target_date}"
        latest = max(past_data, key=lambda entry: entry["date"])
        return latest.get("bookValuePerShare", "No BVPS data available")

    def get_financial_metrics(
        ticker_symbol: Annotated[str, "ticker symbol"],
        years: Annotated[int, "number of the years to search from, default to 4"] = 4
    ) -> pd.DataFrame:
        """Get the financial metrics for a given stock for the last 'years' years"""
        df = pd.DataFrame()

        # One request per endpoint covers every year (was re-fetched once per year)
        income_data = _fmp_get("income-statement", symbol=ticker_symbol, limit=years).json()
        key_metrics_data = _fmp_get("key-metrics", symbol=ticker_symbol, limit=years).json()
        ratios_data = _fmp_get("ratios", symbol=ticker_symbol, limit=years).json()

        for year_offset in range(years):
            # Extracting needed metrics for each year
            if income_data and key_metrics_data and ratios_data:
                metrics = {
                    "Revenue": round(income_data[year_offset]["revenue"] / 1e6),
                    "Revenue Growth": _revenue_growth(income_data, year_offset, missing="N/A"),
                    "Gross Revenue": round(income_data[year_offset]["grossProfit"] / 1e6),
                    "Gross Margin": round((income_data[year_offset]["grossProfit"] / income_data[year_offset]["revenue"]),2),
                    "EBITDA": round(income_data[year_offset]["ebitda"] / 1e6),
                    # stable dropped income-statement ratio fields such as ebitdaratio
                    "EBITDA Margin": round((income_data[year_offset]["ebitda"] / income_data[year_offset]["revenue"]),2),
                    "FCF": round(key_metrics_data[year_offset]["enterpriseValue"] / key_metrics_data[year_offset]["evToOperatingCashFlow"] / 1e6),
                    "FCF Conversion": round(((key_metrics_data[year_offset]["enterpriseValue"] / key_metrics_data[year_offset]["evToOperatingCashFlow"]) / income_data[year_offset]["netIncome"]),2),
                    "ROIC":"{}%".format(round((key_metrics_data[year_offset]["returnOnInvestedCapital"])*100,1)),
                    "EV/EBITDA": round((key_metrics_data[year_offset]["evToEBITDA"]),2),
                    "PE Ratio": round(ratios_data[year_offset]["priceToEarningsRatio"],2),
                    "PB Ratio": round(ratios_data[year_offset]["priceToBookRatio"],2),
                }
                # Append the year and metrics to the DataFrame
                # Extracting the year from the date
                year = income_data[year_offset]["date"][:4]
                df[year] = pd.Series(metrics)

        df = df.sort_index(axis=1)

        return df

    def get_competitor_financial_metrics(
        ticker_symbol: Annotated[str, "ticker symbol"], 
        competitors: Annotated[List[str], "list of competitor ticker symbols"],  
        years: Annotated[int, "number of the years to search from, default to 4"] = 4
    ) -> dict:
        """Get financial metrics for the company and its competitors."""
        all_data = {}

        symbols = [ticker_symbol] + competitors  # Combine company and competitors into one list
    
        for symbol in symbols:
            income_data = _fmp_get("income-statement", symbol=symbol, limit=years).json()
            ratios_data = _fmp_get("ratios", symbol=symbol, limit=years).json()
            key_metrics_data = _fmp_get("key-metrics", symbol=symbol, limit=years).json()

            metrics = {}

            if income_data and ratios_data and key_metrics_data:
                for year_offset in range(years):
                    metrics[year_offset] = {
                        "Revenue": round(income_data[year_offset]["revenue"] / 1e6),
                        "Revenue Growth": _revenue_growth(income_data, year_offset, missing=None),
                        "Gross Margin": round((income_data[year_offset]["grossProfit"] / income_data[year_offset]["revenue"]),2),
                        "EBITDA Margin": round((income_data[year_offset]["ebitda"] / income_data[year_offset]["revenue"]),2),
                        "FCF Conversion": round((
                            key_metrics_data[year_offset]["enterpriseValue"] 
                            / key_metrics_data[year_offset]["evToOperatingCashFlow"] 
                            / income_data[year_offset]["netIncome"]
                            if key_metrics_data[year_offset]["evToOperatingCashFlow"] != 0 else None
                        ),2),
                        "ROIC":"{}%".format(round((key_metrics_data[year_offset]["returnOnInvestedCapital"])*100,1)),
                        "EV/EBITDA": round((key_metrics_data[year_offset]["evToEBITDA"]),2),
                    }

            df = pd.DataFrame.from_dict(metrics, orient='index')
            df = df.sort_index(axis=1)
            all_data[symbol] = df

        return all_data



if __name__ == "__main__":
    from finrobot.utils import register_keys_from_json

    register_keys_from_json("config_api_keys")
    FMPUtils.get_sec_report("NEE", "2024")
