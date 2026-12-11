#!/usr/bin/env python
# coding: utf-8

import os
import sys
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from modules.news_fallback import MAX_TEXT_CHARS, company_news_from_webrouter
from modules.news_integrator import get_enhanced_company_news

# Yesterday, so the article stays inside the 5-day window that
# get_enhanced_company_news applies, whatever day the tests run.
RECENT = (date.today() - timedelta(days=1)).isoformat()

NEWS = [
    SimpleNamespace(
        url="https://www.example-news.com/ibm-earnings",
        title="IBM beats quarterly earnings estimates",
        description="IBM (IBM) reported quarterly revenue above forecasts.",
        content="long search content",
        published_date=RECENT,
    ),
    SimpleNamespace(
        url="https://markets.example.com/ibm-deal",
        title="IBM announces acquisition",
        description="IBM agreed to acquire a software company.",
        content=None,
        published_date=None,
    ),
]
FILINGS = [
    SimpleNamespace(
        url="https://www.sec.gov/Archives/edgar/data/51143/ibm-8k.htm",
        title="IBM 8-K",
        description="Current report filed by IBM.",
        content=None,
        published_date=None,
    ),
    # Also returned by the news search: kept once.
    NEWS[0],
]


class _FakeRouter:
    def __init__(self, news=NEWS, filings=FILINGS, documents=None, fail=()):
        self.news, self.filings = news, filings
        self.documents = documents or []
        self.fail = fail
        self.searches, self.extracts = [], []

    def search(self, query, **kwargs):
        self.searches.append((query, kwargs))
        if "search" in self.fail:
            raise RuntimeError("search backend down")
        results = self.filings if kwargs.get("include_domains") else self.news
        return SimpleNamespace(results=results)

    def extract(self, urls, **kwargs):
        self.extracts.append((urls, kwargs))
        if "extract" in self.fail:
            raise RuntimeError("extract backend down")
        return SimpleNamespace(documents=self.documents)


def test_maps_search_results_to_fmp_news_fields():
    router = _FakeRouter()
    news = company_news_from_webrouter("IBM", "IBM", read_top=0, router=router)

    assert [a["url"] for a in news] == [NEWS[0].url, NEWS[1].url, FILINGS[0].url]
    assert news[0] == {
        "symbol": "IBM",
        "title": "IBM beats quarterly earnings estimates",
        "publishedDate": RECENT,
        "text": "IBM (IBM) reported quarterly revenue above forecasts.",
        "site": "example-news.com",
        "url": NEWS[0].url,
    }
    assert news[1]["publishedDate"] == ""
    assert news[2]["site"] == "sec.gov"
    assert router.extracts == []


def test_searches_news_in_the_window_and_filings_on_sec_gov():
    router = _FakeRouter()
    company_news_from_webrouter("IBM", "International Business Machines", days_back=5, limit=20, router=router)

    (news_query, news_kwargs), (filings_query, filings_kwargs) = router.searches
    assert news_query == "International Business Machines (IBM) stock news"
    assert news_kwargs == {"max_results": 20, "recency": "week", "include_domains": None}
    assert "IBM" in filings_query and "8-K" in filings_query
    assert filings_kwargs == {"max_results": 20, "recency": "month", "include_domains": ["sec.gov"]}


def test_without_filings_only_news_is_searched():
    router = _FakeRouter()
    news = company_news_from_webrouter("IBM", include_filings=False, read_top=0, router=router)
    assert len(router.searches) == 1
    assert [a["site"] for a in news] == ["example-news.com", "markets.example.com"]


def test_reads_the_top_pages_as_text():
    page = SimpleNamespace(url=NEWS[0].url, content="  Full article text. " * 200, published_date=None)
    dated = SimpleNamespace(url=NEWS[1].url, content="Deal details.", published_date="2026-12-05")
    router = _FakeRouter(documents=[page, dated])

    news = company_news_from_webrouter("IBM", read_top=2, router=router)

    assert router.extracts == [([NEWS[0].url, NEWS[1].url], {"format": "text"})]
    assert news[0]["text"].startswith("Full article text.")
    assert len(news[0]["text"]) == MAX_TEXT_CHARS
    assert news[1]["text"] == "Deal details."
    assert news[1]["publishedDate"] == "2026-12-05"
    assert news[2]["text"] == "Current report filed by IBM."  # not read, keeps the snippet


def test_extract_failure_keeps_search_snippets(capsys):
    router = _FakeRouter(fail=("extract",))
    news = company_news_from_webrouter("IBM", router=router)
    assert news[0]["text"] == NEWS[0].description
    assert "keeping search snippets" in capsys.readouterr().out


def test_search_failure_returns_none(capsys):
    assert company_news_from_webrouter("IBM", router=_FakeRouter(fail=("search",))) is None
    out = capsys.readouterr().out
    assert "Web news search failed for IBM" in out
    assert "No web news found for IBM." in out


def test_limit_caps_the_merged_results():
    news = company_news_from_webrouter("IBM", limit=2, read_top=0, router=_FakeRouter())
    assert len(news) == 2


def test_web_news_feeds_the_enhanced_news_pipeline():
    news = company_news_from_webrouter("IBM", "IBM", read_top=0, router=_FakeRouter())
    result = get_enhanced_company_news("IBM", api_key=None, days_back=5, raw_news=news)

    titles = [a["title"] for a in result["articles"]]
    assert "IBM beats quarterly earnings estimates" in titles
    assert "IBM announces acquisition" in titles  # no date: kept
    assert sum(result["sentiment_overview"].values()) == len(result["articles"])


# The test below runs the real WebRouter client with HTTP replaced by a local
# stub (both httpx and requests), so nothing leaves the machine.


def test_webrouter_sends_no_key_from_the_environment(monkeypatch, capsys):
    pytest.importorskip("web_router")
    httpx = pytest.importorskip("httpx")
    requests = pytest.importorskip("requests")
    secret = "key-from-environment"
    for name in ("TAVILY_API_KEY", "EXA_API_KEY", "BRAVE_API_KEY", "NIMBLE_API_KEY", "SERPAPI_API_KEY"):
        monkeypatch.setenv(name, secret)
    sent = []

    def handle_request(self, request):
        sent.append((str(request.url), str(request.headers), request.read()))
        return httpx.Response(503, json={"error": "unavailable"}, request=request)

    def send(self, request, **kwargs):
        sent.append((request.url, str(request.headers), request.body or b""))
        response = requests.Response()
        response.status_code, response.url, response.request = 503, request.url, request
        response._content = b'{"error": "unavailable"}'
        return response

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)

    assert company_news_from_webrouter("IBM", "IBM") is None
    assert sent, "the keyless search should have been attempted"
    for url, headers, body in sent:
        assert secret not in url
        assert secret not in headers
        body = body if isinstance(body, bytes) else body.encode()
        assert secret.encode() not in body
    assert "No web news found for IBM." in capsys.readouterr().out
