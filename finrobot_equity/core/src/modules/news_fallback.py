#!/usr/bin/env python
# coding: utf-8
"""Optional keyless fallback for company news when FMP cannot serve it.

The news step reads FMP's ``/api/v3/stock_news``, a legacy endpoint that many
keys answer with HTTP 402/403, and the report then has no news section or
catalysts. With ``--enable-web-news-fallback``, this module searches the web
for recent company news and SEC filings through WebRouter, reads the top pages
as plain text, and returns articles in the shape ``get_company_news`` returns
(``symbol``, ``title``, ``publishedDate``, ``text``, ``site``, ``url``).

It needs no API key and ``pip install webrouter`` (Python 3.11+). The router is
built with ``use_environment=False``, so no credential in the process
environment is read or sent.
"""

from __future__ import annotations

from urllib.parse import urlsplit

FILINGS_DOMAINS = ["sec.gov"]
MAX_TEXT_CHARS = 2000


def build_router():
    """A keyless WebRouter, or None when webrouter is not installed."""
    try:
        from web_router import WebRouter
    except ImportError:
        print("Web news fallback needs WebRouter: pip install webrouter (Python 3.11+).")
        return None
    return WebRouter(use_environment=False)


def _recency(days_back: int) -> str:
    if days_back <= 1:
        return "day"
    if days_back <= 7:
        return "week"
    if days_back <= 31:
        return "month"
    return "year"


def _site(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def company_news_from_webrouter(
    ticker: str,
    company_name: str | None = None,
    days_back: int = 5,
    limit: int = 50,
    read_top: int = 5,
    include_filings: bool = True,
    router=None,
) -> list[dict] | None:
    """Finds recent news and SEC filings for a company and reads the top pages.

    Searches news within ``days_back`` and, with ``include_filings``, sec.gov
    filings from the last month or more. The first ``read_top`` results are read
    as plain text; the rest keep the search snippet. Returns None when
    webrouter is missing or nothing is found.
    """
    if router is None:
        router = build_router()
        if router is None:
            return None

    name = company_name or ticker
    searches = [(f"{name} ({ticker}) stock news", None, _recency(days_back))]
    if include_filings:
        searches.append((f"{name} {ticker} SEC filing 8-K 10-Q 10-K", FILINGS_DOMAINS, _recency(max(days_back, 30))))

    articles, seen = [], set()
    for query, domains, recency in searches:
        try:
            response = router.search(query, max_results=limit, recency=recency, include_domains=domains)
        except Exception as e:  # WebRouter masks keys out of provider errors
            print(f"Web news search failed for {ticker}: {e}")
            continue
        for result in response.results:
            if not result.url or result.url in seen:
                continue
            seen.add(result.url)
            articles.append({
                "symbol": ticker,
                "title": result.title or "",
                "publishedDate": result.published_date or "",
                "text": (result.description or result.content or "")[:MAX_TEXT_CHARS],
                "site": _site(result.url),
                "url": result.url,
            })

    articles = articles[:limit]
    if not articles:
        print(f"No web news found for {ticker}.")
        return None

    to_read = [a["url"] for a in articles[:read_top]]
    if to_read:
        try:
            extracted = router.extract(to_read, format="text")
        except Exception as e:
            print(f"Could not read news pages for {ticker}, keeping search snippets: {e}")
        else:
            documents = {doc.url: doc for doc in extracted.documents}
            for article in articles:
                doc = documents.get(article["url"])
                if doc is None or not doc.content:
                    continue
                article["text"] = doc.content.strip()[:MAX_TEXT_CHARS]
                if not article["publishedDate"] and doc.published_date:
                    article["publishedDate"] = doc.published_date

    print(f"Found {len(articles)} web news articles and filings for {ticker}")
    return articles
