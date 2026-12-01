#!/usr/bin/env python
# coding: utf-8

import os
import sys
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from modules.html_template_professional import render_professional_html_report
from modules.retail_sentiment_client import (
    RetailSentimentClient,
    format_retail_sentiment_for_prompt,
)
from modules.html_renderer import format_retail_sentiment_html
from modules.common_utils import load_config
from modules.html_template_professional import format_retail_sentiment_html_professional
from modules.professional_pdf_report import ProfessionalEquityReport
from modules.text_generator_agents import generate_text_section


class _Response:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_example_config_selects_canonical_origin():
    config = load_config(os.path.join(os.path.dirname(__file__), "..", "config", "config.ini.example"))
    assert config.get("API_KEYS", "adanos_base_url") == "https://api.adanos.com"


def test_get_snapshot_aggregates_available_sources(monkeypatch):
    fixtures = {
        "/reddit/stocks/v1/compare": {
            "stocks": [
                {
                    "ticker": "TSLA",
                    "buzz_score": 82.0,
                    "bullish_pct": 58.0,
                    "mentions": 1200,
                    "trend": "rising",
                }
            ]
        },
        "/x/stocks/v1/compare": {
            "stocks": [
                {
                    "ticker": "TSLA",
                    "buzz_score": 76.0,
                    "bullish_pct": 54.0,
                    "mentions": 3400,
                    "trend": "stable",
                }
            ]
        },
        "/news/stocks/v1/compare": {
            "stocks": [
                {
                    "ticker": "TSLA",
                    "buzz_score": 70.0,
                    "bullish_pct": 52.0,
                    "mentions": 500,
                    "trend": "stable",
                }
            ]
        },
        "/polymarket/stocks/v1/compare": {
            "stocks": [
                {
                    "ticker": "TSLA",
                    "buzz_score": 68.0,
                    "bullish_pct": 62.0,
                    "trade_count": 480,
                    "trend": "rising",
                }
            ]
        },
    }
    windows = []
    urls = []

    def fake_get(url, **kwargs):
        urls.append(url)
        path = urlsplit(url).path
        assert kwargs["params"]["tickers"] == "TSLA"
        assert "days" not in kwargs["params"]
        from_date = date.fromisoformat(kwargs["params"]["from"])
        to_date = date.fromisoformat(kwargs["params"]["to"])
        assert (to_date - from_date).days == 6
        windows.append((kwargs["params"]["from"], kwargs["params"]["to"]))
        assert kwargs["headers"]["X-API-Key"] == "test-key"
        return _Response(fixtures[path])

    monkeypatch.setattr("modules.retail_sentiment_client.requests.get", fake_get)

    snapshot = RetailSentimentClient(api_key="test-key").get_snapshot("tsla")

    assert snapshot["ticker"] == "TSLA"
    assert snapshot["coverage"] == "4/4"
    assert snapshot["average_buzz"] == 74.0
    assert snapshot["bullish_avg"] == 56.5
    assert snapshot["source_alignment"] == "Bullish alignment"
    assert len(set(windows)) == 1
    assert len(windows) == 4
    assert urls == [
        f"https://api.adanos.com/{platform}/stocks/v1/compare"
        for platform in ("reddit", "x", "news", "polymarket")
    ]
    assert [source["key"] for source in snapshot["sources"]] == [
        "reddit",
        "x",
        "news",
        "polymarket",
    ]


def test_get_snapshot_skips_failed_source(monkeypatch):
    def fake_get(url, **kwargs):
        if "reddit" in url:
            raise RuntimeError("temporary upstream failure")
        if "x" in url:
            return _Response(
                {
                    "stocks": [
                        {
                            "ticker": "MSFT",
                            "buzz_score": 71.0,
                            "bullish_pct": 49.0,
                            "mentions": 900,
                            "trend": "stable",
                        }
                    ]
                }
            )
        return _Response({"stocks": []})

    monkeypatch.setattr("modules.retail_sentiment_client.requests.get", fake_get)

    snapshot = RetailSentimentClient(api_key="test-key").get_snapshot("MSFT")

    assert snapshot["coverage"] == "1/4"
    assert snapshot["average_buzz"] == 71.0
    assert snapshot["bullish_avg"] == 49.0
    assert snapshot["source_alignment"] == "Single-source signal"
    assert snapshot["sources"][0]["has_data"] is False
    assert snapshot["sources"][1]["has_data"] is True


@pytest.mark.parametrize("days_back,from_date", [(1, "2026-01-01"), (7, "2025-12-26")])
def test_snapshot_sends_one_inclusive_utc_window(monkeypatch, days_back, from_date):
    calls = []

    class Clock:
        reads = 0

        @classmethod
        def now(cls, tz):
            value = datetime(2026, 1, 1, 0, 30, tzinfo=timezone.utc) + timedelta(days=cls.reads)
            cls.reads += 1
            return value.astimezone(tz)

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return _Response({"stocks": []})

    monkeypatch.setattr("modules.retail_sentiment_client.datetime", Clock, raising=False)
    monkeypatch.setattr("modules.retail_sentiment_client.requests.get", fake_get)

    snapshot = RetailSentimentClient(
        api_key="test-key", base_url="https://sentiment.example.test/api/", timeout=3,
    ).get_snapshot(" $tsla ", days_back=days_back)

    assert calls == [
        (
            f"https://sentiment.example.test/api/{platform}/stocks/v1/compare",
            {
                "params": {"tickers": "TSLA", "from": from_date, "to": "2026-01-01"},
                "headers": {"X-API-Key": "test-key"},
                "timeout": 3,
            },
        )
        for platform in ("reddit", "x", "news", "polymarket")
    ]
    assert snapshot["period_days"] == days_back
    assert snapshot["coverage"] == "0/4"
    assert snapshot["coverage_ratio"] == 0
    assert snapshot["average_buzz"] is None
    assert snapshot["bullish_avg"] is None
    assert snapshot["source_alignment"] == "No coverage"
    assert all(not source["has_data"] for source in snapshot["sources"])


@pytest.mark.parametrize("failure", ["timeout", "http", "json"])
def test_snapshot_keeps_news_when_other_sources_fail_or_are_missing(monkeypatch, failure):
    class FailedResponse(_Response):
        def raise_for_status(self):
            if failure == "http":
                raise requests.HTTPError("503 service unavailable")

        def json(self):
            raise ValueError("Invalid JSON")

    def fake_get(url, **kwargs):
        if "/reddit/" in url:
            if failure == "timeout":
                raise requests.Timeout("Timed out")
            return FailedResponse({})
        if "/news/" in url:
            return _Response({"stocks": [
                {"ticker": "OTHER", "buzz_score": 99, "bullish_pct": 99, "mentions": 999},
                {"ticker": "TSLA", "buzz_score": 72, "bullish_pct": None, "mentions": 12},
            ]})
        return _Response({"stocks": []})

    monkeypatch.setattr("modules.retail_sentiment_client.requests.get", fake_get)
    snapshot = RetailSentimentClient(api_key="test-key").get_snapshot("TSLA")

    assert snapshot["coverage"] == "1/4"
    assert snapshot["coverage_ratio"] == 0.25
    assert snapshot["average_buzz"] == 72
    assert snapshot["bullish_avg"] is None
    assert snapshot["source_alignment"] == "No coverage"
    assert snapshot["sources"][2] == {
        "key": "news", "label": "News", "buzz_score": 72, "bullish_pct": None,
        "activity_label": "Mentions", "activity_value": 12, "trend": "n/a", "has_data": True,
    }
    assert [source["has_data"] for source in snapshot["sources"]] == [False, False, True, False]


@pytest.mark.parametrize("formatter", [
    format_retail_sentiment_for_prompt,
    format_retail_sentiment_html,
    format_retail_sentiment_html_professional,
])
def test_formatters_omit_absent_snapshot_and_default_to_four_sources(formatter):
    assert formatter({}) == ""
    rendered = formatter({"sources": [{
        "label": "News", "buzz_score": 72, "bullish_pct": None,
        "activity_label": "Mentions", "activity_value": 12, "trend": "n/a", "has_data": True,
    }]})
    assert "0/4" in rendered
    assert "No coverage" in rendered or "N/A" in rendered
    assert "News" in rendered
    assert "12" in rendered


def test_legacy_html_omits_snapshot_without_available_sources():
    assert format_retail_sentiment_html({"sources": []}) == ""
    assert format_retail_sentiment_html({"sources": [{"has_data": False}]}) == ""


def test_pdf_news_section_is_optional_and_defaults_to_four_sources(tmp_path):
    report = ProfessionalEquityReport(str(tmp_path / "unused.pdf"), {})
    report.build_news_section()
    assert report.elements == []

    report.data["retail_sentiment"] = {"sources": [{
        "label": "News", "buzz_score": 72, "bullish_pct": None,
        "activity_label": "Mentions", "activity_value": 12, "trend": "n/a", "has_data": True,
    }]}
    report.build_news_section()
    text = "\n".join(item.getPlainText() for item in report.elements if hasattr(item, "getPlainText"))
    assert "Retail Sentiment Insights" in text
    assert "Coverage: 0/4" in text
    assert "Source Alignment: No coverage" in text
    assert "Average Buzz" not in text
    assert "Bullish Avg" not in text
    assert "News: Buzz 72/100, Bullish N/A, Mentions 12, Trend n/a" in text


@pytest.mark.parametrize("prompt_type,include_snapshot", [
    ("news_summary", True), ("news_summary", False), ("valuation_overview", True),
])
def test_text_generation_uses_sentiment_only_for_opted_in_news(monkeypatch, prompt_type, include_snapshot):
    prompts = []

    def create(**kwargs):
        prompts.append(kwargs["messages"][1]["content"])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Draft."))])

    monkeypatch.setattr("modules.text_generator_agents.OpenAI", lambda **kwargs: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
    ))
    data = {}
    if include_snapshot:
        data["retail_sentiment"] = {
            "coverage": "1/4", "sources": [{
                "label": "News", "buzz_score": 72, "bullish_pct": None,
                "activity_label": "Mentions", "activity_value": 12, "trend": "n/a", "has_data": True,
            }],
        }

    assert generate_text_section(data, prompt_type, "test-key", "Tesla", "TSLA") == "Draft."
    assert len(prompts) == 1
    if prompt_type == "news_summary" and include_snapshot:
        assert "Coverage: 1/4" in prompts[0]
        assert "News: buzz 72/100, bullish N/A, mentions 12, trend n/a" in prompts[0]
    else:
        assert "Retail Sentiment Insights" not in prompts[0]


def test_prompt_formatter_renders_retail_sentiment_snapshot():
    prompt_block = format_retail_sentiment_for_prompt(
        {
            "average_buzz": 73.9,
            "bullish_avg": 57.1,
            "source_alignment": "Partial divergence",
            "coverage": "2/4",
            "sources": [
                {
                    "label": "Reddit",
                    "buzz_score": 81.0,
                    "bullish_pct": 61.0,
                    "activity_label": "Mentions",
                    "activity_value": 1450,
                    "trend": "rising",
                    "has_data": True,
                },
                {
                    "label": "Polymarket",
                    "buzz_score": 66.8,
                    "bullish_pct": 53.2,
                    "activity_label": "Trades",
                    "activity_value": 320,
                    "trend": "stable",
                    "has_data": True,
                },
            ],
        }
    )

    assert "## Retail Sentiment Insights" in prompt_block
    assert "Average Buzz: 73.9/100" in prompt_block
    assert "Bullish Avg: 57.1%" in prompt_block
    assert "Source Alignment: Partial divergence" in prompt_block
    assert "Reddit: buzz 81.0/100, bullish 61.0%, mentions 1450, trend rising" in prompt_block
    assert "Polymarket: buzz 66.8/100, bullish 53.2%, trades 320, trend stable" in prompt_block


def test_html_formatter_renders_retail_sentiment_block():
    html = format_retail_sentiment_html(
        {
            "average_buzz": 70.3,
            "bullish_avg": 52.4,
            "source_alignment": "Neutral alignment",
            "coverage": "2/4",
            "sources": [
                {
                    "label": "Reddit",
                    "buzz_score": 72.0,
                    "bullish_pct": 49.0,
                    "activity_label": "Mentions",
                    "activity_value": 840,
                    "trend": "stable",
                    "has_data": True,
                }
            ],
        }
    )

    assert "Retail Sentiment Insights" in html
    assert "Average Buzz: 70.3/100" in html
    assert "Source Alignment: Neutral alignment" in html
    assert "Reddit" in html


def test_professional_report_renders_retail_sentiment_section():
    html = render_professional_html_report(
        {
            "company_name_full": "Tesla, Inc.",
            "company_ticker": "TSLA",
            "share_price": "$180.00",
            "target_price": "$210.00",
            "news_summary": "Recent developments remain mixed.",
            "retail_sentiment": {
                "average_buzz": 74.4,
                "bullish_avg": 58.8,
                "source_alignment": "Bullish alignment",
                "coverage": "2/4",
                "sources": [
                    {
                        "label": "Reddit",
                        "buzz_score": 79.1,
                        "bullish_pct": 55.0,
                        "activity_label": "Mentions",
                        "activity_value": 1220,
                        "trend": "rising",
                        "has_data": True,
                    }
                ],
            },
        }
    )

    assert "Retail Sentiment Insights" in html
    assert "Average Buzz" in html
    assert "74.4/100" in html
    assert "Bullish alignment" in html
