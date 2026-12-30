"""FMPUtils must call FMP's /stable host: the legacy /api/v3 and /api/v4 families
answer 403 "Legacy Endpoint" for accounts created after 2025-08-31 (issue #73)."""

import os
import sys
import types
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

AUTOGEN_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, AUTOGEN_ROOT)

# Load fmp_utils without finrobot.data_source.__init__, which imports every
# provider SDK (finnhub, praw, sec-api, ...).
if "finrobot.data_source" not in sys.modules:
    _pkg = types.ModuleType("finrobot.data_source")
    _pkg.__path__ = [os.path.join(AUTOGEN_ROOT, "finrobot", "data_source")]
    sys.modules["finrobot.data_source"] = _pkg

from finrobot.data_source import fmp_utils  # noqa: E402
from finrobot.data_source.fmp_utils import FMPUtils  # noqa: E402

STABLE = "https://financialmodelingprep.com/stable/"


def _year(y, revenue, ebitda):
    return {"date": f"{y}-09-27", "fiscalYear": str(y), "revenue": revenue, "grossProfit": revenue * 0.45,
            "ebitda": ebitda, "netIncome": revenue * 0.25}


PAYLOADS = {
    "income-statement": [_year(2025, 400.0e9, 140e9), _year(2024, 380.0e9, 130e9), _year(2023, 370.0e9, 125e9)],
    "key-metrics": [{"date": f"{y}-09-27", "enterpriseValue": 3.0e12, "evToOperatingCashFlow": 25.0,
                     "returnOnInvestedCapital": 0.5, "evToEBITDA": 20.0} for y in (2025, 2024, 2023)],
    "ratios": [{"date": f"{y}-09-27", "priceToEarningsRatio": 30.0, "priceToBookRatio": 50.0,
                "bookValuePerShare": 4.0 + (2025 - y)} for y in (2025, 2024, 2023)],
    "price-target-consensus": [{"symbol": "AAPL", "targetHigh": 350, "targetLow": 200,
                                "targetConsensus": 290.5, "targetMedian": 300}],
    "historical-market-capitalization": [{"symbol": "AAPL", "date": "2025-10-01", "marketCap": 3.9e12}],
}

SEC_PAGE = [
    {"symbol": "AAPL", "filingDate": "2025-10-31 00:00:00", "formType": "10-K",
     "link": "https://sec.gov/idx", "finalLink": "https://sec.gov/aapl-10k-2025.htm"},
    {"symbol": "AAPL", "filingDate": "2025-11-02 00:00:00", "formType": "4", "link": "x", "finalLink": "y"},
    {"symbol": "AAPL", "filingDate": "2025-08-01 00:00:00", "formType": "10-Q", "link": "x", "finalLink": "z"},
]


class _Resp:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(response=self)


@pytest.fixture
def fmp(monkeypatch):
    monkeypatch.setenv("FMP_API_KEY", "test-key")
    calls = []

    def fake_get(url, params=None, timeout=None, **kwargs):
        assert url.startswith(STABLE), f"non-stable FMP URL: {url}"
        path = url[len(STABLE):]
        calls.append((path, dict(params or {})))
        if path == "sec-filings-search/symbol":
            return _Resp(SEC_PAGE if params["from"].startswith("2025") or params["to"].startswith("2025") else [])
        return _Resp(PAYLOADS[path][: params.get("limit")])

    monkeypatch.setattr(fmp_utils.requests, "get", fake_get)
    return calls


def test_no_legacy_endpoints_left_in_module():
    with open(fmp_utils.__file__, encoding="utf-8") as f:
        source = f.read()
    assert "financialmodelingprep.com/api/v3" not in source
    assert "financialmodelingprep.com/api/v4" not in source


def test_symbol_and_key_sent_as_query_params(fmp):
    FMPUtils.get_historical_market_cap("AAPL", "2025-10-01")
    path, params = fmp[0]
    assert path == "historical-market-capitalization"
    assert params["symbol"] == "AAPL" and params["apikey"] == "test-key"


def test_target_price_range_from_consensus(fmp):
    assert FMPUtils.get_target_price("AAPL", "2025-10-01") == "200 - 350 (md. 300)"


def test_sec_report_for_year_picks_10k(fmp):
    out = FMPUtils.get_sec_report("AAPL", "2025")
    assert out == "Link: https://sec.gov/aapl-10k-2025.htm\nFiling Date: 2025-10-31"
    path, params = fmp[0]
    assert path == "sec-filings-search/symbol"
    assert (params["from"], params["to"]) == ("2025-01-01", "2025-12-31")


def test_sec_report_missing_year(fmp):
    assert FMPUtils.get_sec_report("AAPL", "1999") == "No 10-K filing found for AAPL (1999)"


def test_historical_market_cap(fmp):
    assert FMPUtils.get_historical_market_cap("AAPL", "2025-10-01") == 3.9e12


def test_bvps_read_from_ratios(fmp):
    assert FMPUtils.get_historical_bvps("AAPL", "2024-10-01") == 5.0
    assert fmp[0][0] == "ratios", "stable moved bookValuePerShare from key-metrics to ratios"


def test_financial_metrics_use_stable_field_names(fmp):
    df = FMPUtils.get_financial_metrics("AAPL", years=3)
    assert list(df.columns) == ["2023", "2024", "2025"]
    m = df["2025"]
    assert m["EBITDA Margin"] == 0.35
    assert m["ROIC"] == "50.0%"
    assert m["EV/EBITDA"] == 20.0
    assert m["PE Ratio"] == 30.0
    assert m["PB Ratio"] == 50.0
    assert len(fmp) == 3, "each endpoint fetched once, not once per year"


def test_revenue_growth_compares_with_previous_fiscal_year(fmp):
    df = FMPUtils.get_financial_metrics("AAPL", years=3)
    # 2025: (400 - 380) / 380, 2024: (380 - 370) / 370, 2023 has no earlier year to compare with
    assert list(df.loc["Revenue Growth"]) == ["N/A", "2.7%", "5.3%"]


def test_bvps_ignores_fiscal_years_ending_after_the_date(fmp):
    # 2025-09-27 is closer, but it had not ended yet on 2025-08-01
    assert FMPUtils.get_historical_bvps("AAPL", "2025-08-01") == 5.0


def test_bvps_without_any_earlier_fiscal_year(fmp):
    assert FMPUtils.get_historical_bvps("AAPL", "2020-01-01") == "No BVPS data on or before 2020-01-01"


def test_competitor_revenue_growth_formula(fmp):
    out = FMPUtils.get_competitor_financial_metrics("AAPL", [], years=2)
    df = out["AAPL"]
    # row 0 is the latest year: (400 - 380) / 380 = 5.3%
    assert df.loc[0, "Revenue Growth"] == "5.3%"
    assert df.loc[1, "Revenue Growth"] is None
    assert df.loc[0, "EV/EBITDA"] == 20.0
    assert df.loc[0, "ROIC"] == "50.0%"


@pytest.mark.parametrize(
    "previous_year, previous_revenue, expected",
    [(2024, 100, "20.0%"), (2023, 100, "N/A"), (2024, 0, "N/A"), (2024, None, "N/A")],
)
def test_revenue_growth_needs_a_usable_previous_year(previous_year, previous_revenue, expected):
    rows = [
        {"date": "2025-12-31", "fiscalYear": "2025", "revenue": 120},
        {"date": f"{previous_year}-12-31", "fiscalYear": str(previous_year), "revenue": previous_revenue},
    ]
    assert fmp_utils._revenue_growth(rows, 0, missing="N/A") == expected


def test_revenue_growth_without_current_revenue():
    rows = [{"fiscalYear": "2025", "revenue": None}, {"fiscalYear": "2024", "revenue": 100}]
    assert fmp_utils._revenue_growth(rows, 0, missing=None) is None


def test_revenue_growth_without_fiscal_year_labels():
    rows = [{"date": "2025-12-31", "revenue": 120}, {"date": "2023-12-31", "revenue": 100}]
    assert fmp_utils._revenue_growth(rows, 0, missing="N/A") == "20.0%"
