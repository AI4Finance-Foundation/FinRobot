#!/usr/bin/env python
# coding: utf-8
"""Optional fallback for the income statement when FMP cannot serve it.

FMP answers some keys with HTTP 402/403 (plan limits, legacy endpoints) or
429 (quota), and the report run stops without an income statement. When an
Alpha Vantage key is configured, this module fetches the same statement from
Alpha Vantage through WebRouter's ``call_data_api`` and returns it in the
column names ``extract_historical_metrics_from_api_data`` already reads.

It is off unless ``alpha_vantage_api_key`` (or ``ALPHAVANTAGE_API_KEY``) is
set, and needs ``pip install webrouter`` (Python 3.11+). The router is built
with ``use_environment=False`` and is given only the configured key, so no
other credential in the process environment is read or sent.
"""

from __future__ import annotations

import pandas as pd

ALPHA_VANTAGE_VENDOR = "alphavantage"
INCOME_STATEMENT_ENDPOINT = "alphavantage.income_statement"

# Alpha Vantage field -> the FMP column name the processor reads.
_FIELD_MAP = {
    "totalRevenue": "revenue",
    "costOfRevenue": "costOfRevenue",
    "grossProfit": "grossProfit",
    "operatingExpenses": "operatingExpenses",
    "sellingGeneralAndAdministrative": "sellingGeneralAndAdministrativeExpenses",
    "researchAndDevelopment": "researchAndDevelopmentExpenses",
    "operatingIncome": "operatingIncome",
    "ebitda": "ebitda",
    "depreciationAndAmortization": "depreciationAndAmortization",
    "interestExpense": "interestExpense",
    "incomeTaxExpense": "incomeTaxExpense",
    "netIncome": "netIncome",
}


class _ConfiguredKey:
    """A WebRouter credential source holding only the configured Alpha Vantage key."""

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    def get(self, vendor, name, env):
        if vendor == ALPHA_VANTAGE_VENDOR and name == "api_key":
            return self._api_key
        return None


def _number(value):
    """Alpha Vantage sends numbers as strings and a missing value as "None"."""
    if value in (None, "", "None"):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def build_router(api_key: str):
    """A WebRouter that sends only ``api_key`` to Alpha Vantage, or None when webrouter is not installed."""
    try:
        from web_router import WebRouter
    except ImportError:
        print("Alpha Vantage fallback needs WebRouter: pip install webrouter (Python 3.11+).")
        return None
    return WebRouter(use_environment=False, data_api_credentials=_ConfiguredKey(api_key))


def income_statement_from_alpha_vantage(
    ticker: str,
    api_key: str,
    period: str = "annual",
    limit: int = 5,
    router=None,
) -> pd.DataFrame | None:
    """Fetches the income statement from Alpha Vantage through WebRouter.

    Returns a DataFrame shaped like ``get_fmp_income_statement``'s (``date``,
    ``year``, ``revenue``, ``costOfRevenue``, ...), newest first, or None when
    no key is set, webrouter is missing, or Alpha Vantage has no data.
    """
    if not api_key:
        return None
    if router is None:
        router = build_router(api_key)
        if router is None:
            return None

    try:
        from web_router import WebRouterError
    except ImportError:  # a test router without webrouter installed
        WebRouterError = Exception

    try:
        response = router.call_data_api(
            INCOME_STATEMENT_ENDPOINT,
            {"function": "INCOME_STATEMENT", "symbol": ticker},
        )
    except WebRouterError as e:
        # WebRouter masks the key out of the vendor's message.
        print(f"Alpha Vantage fallback failed for {ticker}: {e}")
        return None

    data = response.data if isinstance(response.data, dict) else {}
    reports_key = "quarterlyReports" if period in ("quarter", "quarterly") else "annualReports"
    reports = data.get(reports_key) or []
    if not reports:
        # Alpha Vantage answers HTTP 200 with a "Note" or "Information" message
        # when the key's daily quota is used up, and {} for an unknown symbol.
        notice = data.get("Note") or data.get("Information") or data.get("Error Message")
        print(f"No income statement from Alpha Vantage for {ticker}." + (f" {notice}" if notice else ""))
        return None

    rows = []
    for report in reports[:limit]:
        row = {"date": report.get("fiscalDateEnding"), "reportedCurrency": report.get("reportedCurrency")}
        for source, target in _FIELD_MAP.items():
            row[target] = _number(report.get(source))
        rows.append(row)

    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"])
    df["year"] = df["date"].dt.year
    return df.sort_values("date", ascending=False).reset_index(drop=True)
