#!/usr/bin/env python
# coding: utf-8

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from modules import text_generator_agents
from modules.equity_agents.agent_manager import EquityResearchAgentManager
from modules.equity_agents.news_summary_agent import NEWS_SUMMARY_PROMPT
from modules.text_generator_agents import (
    SYSTEM_PROMPTS,
    _prepare_user_prompt,
    generate_text_section,
)

ARTICLES = [
    {
        "title": "Acme reports record quarterly revenue",
        "publishedDate": "2026-12-04T09:00:00",
        "text": "Acme said revenue reached a record $1.2 billion.",
        "site": "Reuters",
    },
    {
        "title": "Acme revenue figure",
        "publishedDate": "2026-12-05T09:00:00",
        "text": "An industry newsletter reports that Acme revenue reached $1.2 billion.",
        "site": "Industry Newsletter",
    },
]


def test_news_summary_prompt_names_the_source_of_each_article():
    prompt = _prepare_user_prompt(
        {"company_news": ARTICLES}, "news_summary", "Acme", "ACME"
    )

    assert "source: Reuters" in prompt
    assert "source: Industry Newsletter" in prompt
    assert "Attribute each claim in the summary to the source outlet" in prompt


def test_news_summary_prompt_accepts_an_article_without_a_source():
    prompt = _prepare_user_prompt(
        {"company_news": [{"title": "Acme update", "text": "Acme update."}]},
        "news_summary",
        "Acme",
        "ACME",
    )

    assert "source: Unknown source" in prompt


def test_non_news_prompts_are_unchanged():
    prompt = _prepare_user_prompt(
        {"company_news": ARTICLES}, "risks", "Acme", "ACME"
    )

    assert "source: Reuters" not in prompt
    assert "Attribute each claim in the summary" not in prompt


def test_news_summary_system_prompt_requires_source_attribution():
    assert "source outlet" in SYSTEM_PROMPTS["news_summary"]


def test_text_generation_sends_sources_and_attribution_instruction(monkeypatch):
    prompts = []

    def create(**kwargs):
        prompts.append(kwargs["messages"])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Draft."))]
        )

    monkeypatch.setattr(
        text_generator_agents,
        "OpenAI",
        lambda **kwargs: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )

    result = generate_text_section(
        {"company_news": ARTICLES}, "news_summary", "test-key", "Acme", "ACME"
    )

    assert result == "Draft."
    assert len(prompts) == 1
    assert "source outlet" in prompts[0][0]["content"]
    assert "source: Reuters" in prompts[0][1]["content"]
    assert "source: Industry Newsletter" in prompts[0][1]["content"]


def test_equity_agent_prompt_includes_the_source_field():
    manager = EquityResearchAgentManager()
    prompt = manager._prepare_financial_data_prompt(
        {"company_news": ARTICLES}, "Acme", "ACME"
    )

    assert "**Source:** Reuters" in prompt
    assert "**Source:** Industry Newsletter" in prompt
    assert "source outlet" in NEWS_SUMMARY_PROMPT
