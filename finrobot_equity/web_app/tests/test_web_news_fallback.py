"""Exercise the web report's opt-in through the existing CLI news step."""
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd
from requests import Response

from finrobot_equity.web_app.tests.test_auth_and_request_logs import _IsolatedWebAppTestCase


class TestWebNewsFallback(_IsolatedWebAppTestCase):
    def test_web_report_uses_the_fallback_only_when_requested(self):
        client = self.client()
        registration = self.register(client, "news@example.com", "TestPassword123!", "News")
        self.assertEqual(registration.status_code, 200, registration.text)

        for fallback, enhanced_news in [(None, False), (False, True), (True, False), (True, True)]:
            with self.subTest(fallback=fallback, enhanced_news=enhanced_news):
                payload = {
                    "ticker": "IBM",
                    "company_name": "IBM",
                    "generate_text": False,
                    "generate_pdf": False,
                    "enable_enhanced_news": enhanced_news,
                    "enable_sensitivity_analysis": False,
                    "enable_catalyst_analysis": False,
                }
                if fallback is not None:
                    payload["enable_web_news_fallback"] = fallback
                self._run_report(client, payload, bool(fallback))

    def _run_report(self, client, payload, expected_fallback):
        article = {
            "symbol": "IBM",
            "title": "IBM announces an acquisition",
            "text": "IBM agreed to acquire a software company.",
            "site": "example.com",
            "url": "https://example.com/ibm",
            "publishedDate": "",
        }
        no_news = Response()
        no_news.status_code = 403
        no_news.url = "https://financialmodelingprep.com/stable/news/stock"
        metrics = pd.DataFrame({"2025A": [100]})

        def run_analysis_command(command, task_id, cwd):
            if Path(command[1]).name == "generate_financial_analysis.py":
                with patch.object(sys, "argv", command[1:]):
                    analysis.main()
            return False  # Stop after financial analysis, before rendering the report.

        with TemporaryDirectory() as directory:
            config = Path(directory, "config.ini")
            config.write_text("[API_KEYS]\nfmp_api_key = test-key\n", encoding="utf-8")
            src = str(Path(self.web_main.SRC_ROOT, "src"))
            with patch.object(sys, "path", [src, *sys.path]):
                import generate_financial_analysis as analysis

            with (
                patch.object(self.web_main, "OUTPUT_DIR", directory),
                patch.object(self.web_main, "CONFIG_DIR", directory),
                patch.object(self.web_main, "run_process", side_effect=run_analysis_command) as run,
                patch("requests.get", return_value=no_news) as fmp_news,
                patch.object(analysis, "get_comprehensive_financial_data", return_value={
                    "income_statement": pd.DataFrame({"year": [2025]}),
                }),
                patch.object(analysis, "extract_historical_metrics_from_api_data", return_value=metrics),
                patch.object(analysis, "calculate_growth_and_forecasts", return_value=metrics),
                patch.object(analysis, "company_news_from_webrouter", return_value=[article]) as search,
            ):
                response = client.post("/api/run", json=payload)

            self.assertEqual(response.status_code, 200, response.text)
            run.assert_called_once()
            fmp_news.assert_called_once()
            self.assertEqual(search.call_count, int(expected_fallback))
            news_file = Path(directory, "IBM", "analysis", "company_news.json")
            self.assertEqual(news_file.is_file(), expected_fallback)
            if expected_fallback:
                self.assertEqual(json.loads(news_file.read_text())[0]["title"], article["title"])
