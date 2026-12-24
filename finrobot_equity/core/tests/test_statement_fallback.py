#!/usr/bin/env python
# coding: utf-8

import os
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from modules.common_utils import load_config
from modules.financial_data_processor import extract_historical_metrics_from_api_data
from modules.statement_fallback import income_statement_from_alpha_vantage


def _report(year, revenue, ebitda="None"):
    return {
        "fiscalDateEnding": f"{year}-12-31",
        "reportedCurrency": "USD",
        "totalRevenue": str(revenue),
        "costOfRevenue": str(revenue // 2),
        "grossProfit": str(revenue - revenue // 2),
        "operatingExpenses": "1000",
        "sellingGeneralAndAdministrative": "800",
        "ebitda": ebitda,
        "netIncome": "500",
    }


PAYLOAD = {
    "symbol": "IBM",
    "annualReports": [_report(2024, 60000, "15000"), _report(2023, 50000), _report(2022, 40000, "9000")],
    "quarterlyReports": [_report(2024, 16000, "4000")],
}


class _FakeRouter:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def call_data_api(self, endpoint, params=None):
        self.calls.append((endpoint, params))
        return SimpleNamespace(data=self.data)


def test_maps_annual_reports_to_fmp_columns():
    router = _FakeRouter(PAYLOAD)
    df = income_statement_from_alpha_vantage("IBM", "test-key", limit=2, router=router)

    assert router.calls == [("alphavantage.income_statement", {"function": "INCOME_STATEMENT", "symbol": "IBM"})]
    assert df["year"].tolist() == [2024, 2023]
    assert df.loc[0, "revenue"] == 60000.0
    assert df.loc[0, "sellingGeneralAndAdministrativeExpenses"] == 800.0
    assert df.loc[0, "ebitda"] == 15000.0
    assert pd.isna(df.loc[1, "ebitda"])  # Alpha Vantage sends "None"


def test_fallback_frame_feeds_the_metrics_processor():
    df = income_statement_from_alpha_vantage("IBM", "test-key", router=_FakeRouter(PAYLOAD))
    metrics = extract_historical_metrics_from_api_data({"income_statement": df})

    revenue = metrics.loc[metrics["metrics"] == "Revenue"]
    assert revenue["2024A"].values[0] == 60000.0
    assert revenue["2022A"].values[0] == 40000.0
    assert metrics.loc[metrics["metrics"] == "EBITDA Margin", "2024A"].values[0] == "25.0%"


def test_quarterly_period_reads_quarterly_reports():
    df = income_statement_from_alpha_vantage("IBM", "test-key", period="quarterly", router=_FakeRouter(PAYLOAD))
    assert df["revenue"].tolist() == [16000.0]


@pytest.mark.parametrize(
    "payload",
    [
        {"Note": "Thank you for using Alpha Vantage! Our standard API rate limit is 25 requests per day."},
        {"Information": "Please consider a premium plan."},
        {},
    ],
)
def test_no_reports_returns_none(payload, capsys):
    assert income_statement_from_alpha_vantage("IBM", "test-key", router=_FakeRouter(payload)) is None
    assert "No income statement from Alpha Vantage for IBM." in capsys.readouterr().out


def test_without_a_key_nothing_is_called():
    router = _FakeRouter(PAYLOAD)
    assert income_statement_from_alpha_vantage("IBM", "", router=router) is None
    assert router.calls == []


def test_example_config_leaves_the_fallback_off():
    config = load_config(os.path.join(os.path.dirname(__file__), "..", "config", "config.ini.example"))
    assert config.get("API_KEYS", "alpha_vantage_api_key") == ""


# The tests below run the real WebRouter client with HTTP replaced by a local
# stub, so nothing leaves the machine.


def _stub_http(monkeypatch, status, payload):
    httpx = pytest.importorskip("httpx")
    sent = []

    def handle_request(self, request):
        sent.append(request)
        return httpx.Response(status, json=payload, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
    return sent


def test_webrouter_sends_only_the_configured_key(monkeypatch):
    pytest.importorskip("web_router")
    monkeypatch.setenv("ALPHAVANTAGE_API_KEY", "key-from-environment")
    sent = _stub_http(monkeypatch, 200, PAYLOAD)

    df = income_statement_from_alpha_vantage("IBM", "configured-key")

    assert df["revenue"].tolist()[0] == 60000.0
    assert len(sent) == 1
    url = urlsplit(str(sent[0].url))
    query = parse_qs(url.query)
    assert url.hostname == "www.alphavantage.co"
    assert query["apikey"] == ["configured-key"]
    assert query["function"] == ["INCOME_STATEMENT"]
    assert query["symbol"] == ["IBM"]


def test_webrouter_http_error_returns_none_and_masks_the_key(monkeypatch, capsys):
    pytest.importorskip("web_router")
    _stub_http(monkeypatch, 429, {"message": "Too many requests"})

    assert income_statement_from_alpha_vantage("IBM", "configured-key") is None
    out = capsys.readouterr().out
    assert "Alpha Vantage fallback failed for IBM" in out
    assert "configured-key" not in out
