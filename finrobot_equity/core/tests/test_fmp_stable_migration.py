#!/usr/bin/env python
# coding: utf-8
"""market_data_api must call FMP's /stable host (legacy /api/v3 and /api/v4 answer
403 "Legacy Endpoint" for accounts created after 2025-08-31) and keep exposing the
legacy field names that the report builders read."""

import os
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from modules import market_data_api as mda

STABLE = "https://financialmodelingprep.com/stable/"

# Stable-shaped sample payloads (field names per FMP's stable API docs)
PAYLOADS = {
    "income-statement": [
        {"date": "2025-09-27", "fiscalYear": "2025", "symbol": "AAPL", "revenue": 416e9, "ebitda": 144e9},
        {"date": "2024-09-28", "fiscalYear": "2024", "symbol": "AAPL", "revenue": 391e9, "ebitda": 134e9},
    ],
    "balance-sheet-statement": [{"date": "2025-09-27", "fiscalYear": "2025", "totalDebt": 98e9}],
    "cash-flow-statement": [{
        "date": "2025-09-27", "fiscalYear": "2025",
        "netCashProvidedByInvestingActivities": 15e9,
        "netCashProvidedByFinancingActivities": -120e9,
    }],
    "ratios": [{
        "date": "2025-09-27", "fiscalYear": "2025",
        "priceToEarningsRatio": 37.3, "priceToBookRatio": 61.4, "debtToEquityRatio": 1.52,
    }],
    "key-metrics": [{"date": "2025-09-27", "fiscalYear": "2025", "evToEBITDA": 27.0, "returnOnEquity": 1.52}],
    "enterprise-values": [
        {"symbol": "AAPL", "date": "2025-09-27", "enterpriseValue": 3.9e12},
        {"symbol": "AAPL", "date": "2024-09-28", "enterpriseValue": 3.5e12},
    ],
    "quote-short": [{"symbol": "AAPL", "price": 262.82, "change": 1.0, "volume": 1000}],
    "quote": [{"symbol": "AAPL", "price": 262.82, "yearHigh": 288.62, "yearLow": 169.21, "previousClose": 261.0}],
    "shares-float": [{"symbol": "AAPL", "outstandingShares": 14.8e9}],
    "price-target-consensus": [{"symbol": "AAPL", "targetHigh": 350, "targetLow": 200, "targetConsensus": 290.5, "targetMedian": 300}],
    "grades": [
        {"symbol": "AAPL", "date": "2025-10-01", "gradingCompany": "A", "previousGrade": "Hold", "newGrade": "Buy", "action": "upgrade"},
        {"symbol": "AAPL", "date": "2025-01-15", "gradingCompany": "B", "previousGrade": "Buy", "newGrade": "Sell", "action": "downgrade"},
    ],
    "profile": [{
        "symbol": "AAPL", "marketCap": 3.9e12, "averageVolume": 48279330, "lastDividend": 1.04,
        "exchange": "NASDAQ", "beta": 1.09, "sector": "Technology", "industry": "Consumer Electronics",
    }],
    "market-capitalization": [{"symbol": "AAPL", "date": "2025-10-01", "marketCap": 3.9e12}],
    "historical-price-eod/full": [
        {"symbol": "AAPL", "date": f"2025-{1 + i // 28:02d}-{1 + i % 28:02d}", "close": 100 + i, "volume": 1000 + i}
        for i in range(260)
    ],
    "news/stock": [{"symbol": "AAPL", "publishedDate": "2025-10-01 10:00:00", "title": "T", "site": "s", "text": "x", "url": "u"}],
}


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


@pytest.fixture
def fmp(monkeypatch):
    calls = []

    def fake_get(url, params=None, timeout=None, **kwargs):
        full = f"{url}?" + "&".join(f"{k}={v}" for k, v in (params or {}).items())
        calls.append(full)
        assert url.startswith(STABLE), f"non-stable FMP URL: {url}"
        return _Resp(PAYLOADS[url[len(STABLE):]])

    monkeypatch.setattr(mda.requests, "get", fake_get)
    return calls


def _query(call):
    return parse_qs(urlsplit(call).query)


def test_no_legacy_endpoints_left_in_module():
    with open(mda.__file__, encoding="utf-8") as f:
        source = f.read()
    for legacy in ("financialmodelingprep.com/api/v3", "financialmodelingprep.com/api/v4"):
        assert legacy not in source, "legacy FMP endpoint family is closed to new accounts"


@pytest.mark.parametrize("fetch,path", [
    (mda.get_fmp_income_statement, "income-statement"),
    (mda.get_fmp_balance_sheet, "balance-sheet-statement"),
    (mda.get_fmp_cash_flow_statement, "cash-flow-statement"),
])
def test_statements_use_stable_symbol_query(fmp, fetch, path):
    df = fetch("AAPL", "k", period="annual", limit=2)
    assert fmp[0].startswith(STABLE + path + "?")
    assert _query(fmp[0])["symbol"] == ["AAPL"]
    assert _query(fmp[0])["period"] == ["annual"]
    assert "year" in df.columns and "calendarYear" in df.columns, "legacy calendarYear kept for report builders"


def test_cash_flow_keeps_legacy_flow_columns(fmp):
    df = mda.get_fmp_cash_flow_statement("AAPL", "k")
    assert df.loc[0, "netCashUsedForInvestingActivites"] == 15e9
    assert df.loc[0, "netCashUsedProvidedByFinancingActivities"] == -120e9


def test_ratios_and_key_metrics_keep_legacy_names(fmp):
    ratios, key_metrics = mda.get_fmp_ratios_and_key_metrics("AAPL", "k")
    assert ratios.loc[0, "priceEarningsRatio"] == 37.3
    assert ratios.loc[0, "debtEquityRatio"] == 1.52
    assert key_metrics.loc[0, "enterpriseValueOverEBITDA"] == 27.0


def test_peer_ev_ebitda_still_populated(fmp):
    ebitda, ev_ebitda = mda.combine_peer_financial_data(["AAPL"], "k", years_limit=2)
    assert ebitda.loc[2025, "AAPL"] == 144e9
    assert ev_ebitda.loc[2025, "AAPL"] == 27.0, "peer EV/EBITDA must survive the evToEBITDA rename"


def test_enterprise_value(fmp):
    df = mda.fetch_fmp_enterprise_value("AAPL", "k", limit=2)
    assert fmp[0].startswith(STABLE + "enterprise-values?")
    assert df["enterpriseValue"].tolist() == [3.5e12, 3.9e12], "sorted oldest first"


def test_current_price_and_market_cap(fmp):
    assert mda.get_fmp_current_price("AAPL", "k") == 262.82
    assert mda.get_fmp_market_cap("AAPL", "k") == 3.9e12


def test_target_price_uses_consensus(fmp):
    assert mda.get_fmp_target_price("AAPL", "k") == 290.5


def test_rating_uses_latest_grade_by_date(fmp):
    assert mda.get_fmp_analyst_rating("AAPL", "k") == "Buy"


def test_profile_keeps_legacy_keys(fmp):
    profile = mda.get_fmp_company_profile("AAPL", "k")
    assert profile["mktCap"] == 3.9e12
    assert profile["volAvg"] == 48279330
    assert profile["lastDiv"] == 1.04
    assert profile["exchangeShortName"] == "NASDAQ"


def test_comprehensive_metrics_from_stable_payloads(fmp):
    m = mda.get_comprehensive_company_metrics("AAPL", "k")
    assert m["market_cap"] == pytest.approx(3900.0)  # billions
    assert m["volume"] == pytest.approx(48.27933)  # millions, from profile.averageVolume
    assert m["exchange"] == "NASDAQ"
    assert m["52w_range"] == "$169.21 - $288.62"
    assert m["shares_outstanding"] == 14.8e9, "stable /quote dropped sharesOutstanding; /shares-float fills it"
    assert m["fwd_pe"] == 37.3
    assert m["pb_ratio"] == 61.4
    assert m["net_debt_to_equity"] == 1.52
    assert m["roe"] == pytest.approx(152.0), "stable moved returnOnEquity to key-metrics"
    assert m["target_price"] == 290.5
    assert m["rating"] == "Buy"


def test_technical_indicators_read_bare_array(fmp):
    result = mda.get_technical_indicators("AAPL", "k")
    assert fmp[0].startswith(STABLE + "historical-price-eod/full?")
    assert result["price"] == 359, "latest close from the stable bare-array payload"
    assert result["sma200"] is not None


def test_news_uses_stable_symbols_param(fmp):
    news = mda.get_company_news("AAPL", "k", days_back=3, limit=10)
    q = _query(fmp[0])
    assert fmp[0].startswith(STABLE + "news/stock?")
    assert q["symbols"] == ["AAPL"] and q["limit"] == ["10"] and "from" in q and "to" in q
    assert news[0]["title"] == "T"
