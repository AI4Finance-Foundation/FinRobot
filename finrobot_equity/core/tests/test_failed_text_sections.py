"""A section the model did not write must say so, in both steps of the report.

Both scripts run through ``main`` with the FMP calls and the OpenAI client
replaced by local stubs, so nothing leaves the machine.
"""

import os
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

import create_equity_report as report
import generate_financial_analysis as analysis
from modules import text_generator_agents

SECTIONS = [
    "tagline",
    "company_overview",
    "investment_overview",
    "valuation_overview",
    "risks",
    "competitor_analysis",
    "major_takeaways",
    "news_summary",
]
REWRITTEN = ["competitor_analysis", "major_takeaways"]  # the sections step two asks for again
NOT_GENERATED = "could not be generated for this report"
CONFIG = """[API_KEYS]
fmp_api_key = test-key
openai_api_key = test-key
openai_base_url = https://llm.example/v1
openai_model = my-model
"""


class FakeOpenAI:
    """Stands in for the OpenAI client and records how it was called."""

    def __init__(self, reply):
        self.reply = reply
        self.base_urls = []
        self.models = []

    def __call__(self, **kwargs):
        self.base_urls.append(kwargs.get("base_url"))
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self._create)))

    def _create(self, **kwargs):
        self.models.append(kwargs["model"])
        if isinstance(self.reply, Exception):
            raise self.reply
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.reply))])


@pytest.fixture
def use_model(monkeypatch):
    def use(reply):
        client = FakeOpenAI(reply)
        monkeypatch.setattr(text_generator_agents, "OpenAI", client)
        return client

    return use


def _step_one(monkeypatch, tmp_path, config=CONFIG):
    (tmp_path / "config.ini").write_text(config)
    for name in ("ADANOS_API_KEY", "ALPHAVANTAGE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    income = pd.DataFrame(
        {
            "date": [f"{year}-12-31" for year in (2025, 2024, 2023)],
            "year": [2025, 2024, 2023],
            # Falling revenue and a loss: nothing here supports praise.
            "revenue": [80.0, 90.0, 100.0],
            "costOfRevenue": [70.0, 70.0, 70.0],
            "sellingGeneralAndAdministrativeExpenses": [30.0, 30.0, 30.0],
            "ebitda": [-20.0, -10.0, 0.1],
            "eps": [-2.0, -1.0, 0.1],
        }
    )
    monkeypatch.setattr(analysis, "get_comprehensive_financial_data", lambda **kwargs: {"income_statement": income})
    news = [
        {"title": "Test Co warns on sales", "publishedDate": "2026-01-05", "text": "Sales fell.", "site": "Reuters"}
    ]
    monkeypatch.setattr(analysis, "get_company_news", lambda **kwargs: news)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "generate_financial_analysis.py",
            *("--company-ticker", "TEST"),
            *("--company-name", "Test Co"),
            *("--config-file", str(tmp_path / "config.ini")),
            *("--output-dir", str(tmp_path)),
            "--generate-text-sections",
        ],
    )
    analysis.main()
    return {name: (tmp_path / f"{name}.txt").read_text(encoding="utf-8") for name in SECTIONS}


def _step_two(monkeypatch, tmp_path, extra_args=("--enable-text-regeneration",)):
    """Run the report step and return the section texts it hands to the renderer, and the HTML."""
    texts = {}
    process = report.process_text_content

    def record(*args, **kwargs):
        texts.update(process(*args, **kwargs))
        return texts

    monkeypatch.setattr(report, "process_text_content", record)
    monkeypatch.setattr(report, "get_technical_indicators", lambda *args, **kwargs: {})
    out_dir = tmp_path / "report"
    files = [arg for name in SECTIONS for arg in (f"--{name.replace('_', '-')}-file", str(tmp_path / f"{name}.txt"))]
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "create_equity_report.py",
            *("--company-ticker", "TEST"),
            *("--company-name", "Test Co"),
            *("--analysis-csv", str(tmp_path / "financial_metrics_and_forecasts.csv")),
            *("--ratios-csv", str(tmp_path / "ratios_raw_data.csv")),
            *("--config-file", str(tmp_path / "config.ini")),
            *("--output-dir", str(out_dir)),
            "--skip-auto-fetch",
            *files,
            *extra_args,
        ],
    )
    report.main()
    return texts, "".join(path.read_text(encoding="utf-8") for path in out_dir.glob("*.html"))


@pytest.mark.parametrize("reply", [RuntimeError("model_not_found"), "", "  \n", None])
def test_a_failed_call_leaves_no_statement_about_the_company(monkeypatch, tmp_path, use_model, capsys, reply):
    use_model(reply)

    texts = _step_one(monkeypatch, tmp_path)

    for name, text in texts.items():
        assert NOT_GENERATED in text, name
        assert "Test Co" not in text, name
    assert "Successfully generated" not in capsys.readouterr().out

    texts, html = _step_two(monkeypatch, tmp_path)

    assert all(NOT_GENERATED in text for text in texts.values())
    assert NOT_GENERATED in html


def test_no_key_and_no_client_leave_no_statement_about_the_company(monkeypatch):
    def broken(**kwargs):
        raise ValueError("bad settings")

    monkeypatch.setattr(text_generator_agents, "OpenAI", broken)
    for key in ("", "test-key"):
        text = text_generator_agents.generate_text_section({}, "valuation_overview", key, "Test Co", "TEST")
        assert text.startswith("Valuation overview " + NOT_GENERATED)


@pytest.mark.parametrize("reply", ["Revenue fell 11% in 2025.", "**Revenue Growth**\nRevenue fell 11% in 2025."])
def test_step_one_keeps_what_the_model_wrote(monkeypatch, tmp_path, use_model, capsys, reply):
    use_model(reply)

    assert set(_step_one(monkeypatch, tmp_path).values()) == {reply}
    assert "was not generated" not in capsys.readouterr().out


def test_step_two_keeps_the_first_text_when_its_own_call_fails(monkeypatch, tmp_path, use_model):
    use_model("Revenue fell 11% in 2025 and the loss doubled.")
    first = _step_one(monkeypatch, tmp_path)
    use_model(RuntimeError("rate limit"))

    texts, html = _step_two(monkeypatch, tmp_path)

    assert texts == first
    assert NOT_GENERATED not in html


def test_step_two_replaces_a_missing_text_when_its_own_call_works(monkeypatch, tmp_path, use_model):
    use_model(RuntimeError("rate limit"))
    _step_one(monkeypatch, tmp_path)
    reply = "Revenue fell 11% in 2025 and the loss doubled, while peers grew."
    use_model(reply)

    texts, _ = _step_two(monkeypatch, tmp_path)

    assert {name for name, text in texts.items() if text == reply} == set(REWRITTEN)


def test_both_steps_use_the_configured_model_and_address(monkeypatch, tmp_path, use_model):
    client = use_model("Revenue fell 11% in 2025 and the loss doubled, while peers grew.")
    _step_one(monkeypatch, tmp_path)
    _step_two(monkeypatch, tmp_path)

    calls = len(SECTIONS) + len(REWRITTEN)
    assert client.models == ["my-model"] * calls
    assert client.base_urls == ["https://llm.example/v1"] * calls


@pytest.mark.parametrize(
    "setting, base_url, model",
    [
        ("", None, "gpt-4o-mini"),
        ("openai_model = my-model\n", None, "my-model"),
        ("openai_base_url = https://llm.example/v1\n", "https://llm.example/v1", "gpt-4o-mini"),
    ],
)
def test_model_and_address_stay_optional(monkeypatch, tmp_path, use_model, capsys, setting, base_url, model):
    config = "[API_KEYS]\nfmp_api_key = test-key\nopenai_api_key = test-key\n" + setting
    client = use_model("Revenue fell 11% in 2025 and the loss doubled, while peers grew.")
    _step_one(monkeypatch, tmp_path, config)
    _step_two(monkeypatch, tmp_path)

    calls = len(SECTIONS) + len(REWRITTEN)
    assert client.base_urls == [base_url] * calls
    assert client.models == [model] * calls
    assert "Text regeneration will be disabled" not in capsys.readouterr().out


@pytest.mark.parametrize("extra_args", [(), ("--enable-text-regeneration",)])
def test_a_table_in_place_of_a_text_is_reported_as_missing(monkeypatch, tmp_path, use_model, extra_args):
    use_model("Revenue fell 11% in 2025 and the loss doubled.")
    _step_one(monkeypatch, tmp_path)
    for name in REWRITTEN:
        (tmp_path / f"{name}.txt").write_text("year,TEST,PEER\n2024,1,2\n2025,3,4\n")
    use_model(RuntimeError("rate limit"))

    texts, _ = _step_two(monkeypatch, tmp_path, extra_args)

    for name in REWRITTEN:
        assert NOT_GENERATED in texts[name]
