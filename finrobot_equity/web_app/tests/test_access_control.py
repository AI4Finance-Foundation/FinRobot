"""Access control regression tests for FinRobot Equity web app (CWE-862)."""
import os
import tempfile
import unittest
import uuid
from unittest.mock import patch

# Isolate SQLite DB before importing the web app
_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_TMP_DIR.name, 'test.db')}"
os.environ["FINROBOT_ADMIN_EMAILS"] = "admin@finrobot-test.local"

from fastapi.testclient import TestClient

from finrobot_equity.web_app import main as web_main
from finrobot_equity.web_app.database import crud
from finrobot_equity.web_app.database.connection import SessionLocal

# Redirect task logs and generated output into the temporary directory
web_main.LOGS_DIR = os.path.join(_TMP_DIR.name, "logs")
os.makedirs(web_main.LOGS_DIR, exist_ok=True)
web_main.OUTPUT_DIR = os.path.join(_TMP_DIR.name, "output")
os.makedirs(web_main.OUTPUT_DIR, exist_ok=True)

REPORT_NAME = "Professional_Equity_Report_ZZTEST.html"
REPORT_MARKER = "FINROBOT-OUTPUT-CANARY"


def _register_and_login(client: TestClient, email: str, password: str, name: str) -> TestClient:
    resp = client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "name": name},
    )
    assert resp.status_code == 200, f"register failed for {email}: {resp.text}"
    assert "session_id" in resp.cookies
    return client


class TestAccessControl(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.anon_client = TestClient(web_main.app)
        cls.alice_client = _register_and_login(
            TestClient(web_main.app),
            "alice@finrobot-test.local",
            "AlicePass123!",
            "Alice",
        )
        cls.bob_client = _register_and_login(
            TestClient(web_main.app),
            "bob@finrobot-test.local",
            "BobPass123!",
            "Bob",
        )
        cls.admin_client = _register_and_login(
            TestClient(web_main.app),
            "admin@finrobot-test.local",
            "AdminPass123!",
            "Admin",
        )

        # Create a task owned by Alice without actually launching the analysis subprocess
        with patch.object(web_main, "execute_analysis_pipeline"):
            resp = cls.alice_client.post(
                "/api/run",
                json={"ticker": "ZZTEST", "company_name": "Alice Secret Co"},
            )
            assert resp.status_code == 200, resp.text
            cls.alice_task_id = resp.json()["task_id"]

        # A generated report for Alice's ticker, plus a file outside any ticker dir
        report_dir = os.path.join(web_main.OUTPUT_DIR, "ZZTEST", "report")
        os.makedirs(report_dir, exist_ok=True)
        with open(os.path.join(report_dir, REPORT_NAME), "w", encoding="utf-8") as f:
            f.write(f"<html>{REPORT_MARKER}</html>")
        with open(os.path.join(_TMP_DIR.name, "secret.txt"), "w", encoding="utf-8") as f:
            f.write("outside output dir")

    @classmethod
    def tearDownClass(cls):
        _TMP_DIR.cleanup()

    def test_admin_endpoints_require_authentication(self):
        for path in [
            "/api/admin/stats",
            "/api/admin/users",
            "/api/admin/users/active",
            "/api/admin/requests",
            "/api/admin/reports",
            "/api/admin/user/1",
        ]:
            resp = self.anon_client.get(path)
            self.assertEqual(resp.status_code, 401, f"{path} should return 401")

    def test_admin_endpoints_reject_non_admin_user(self):
        for path in [
            "/api/admin/stats",
            "/api/admin/users",
            "/api/admin/users/active",
            "/api/admin/requests",
            "/api/admin/reports",
            "/api/admin/user/1",
            "/api/logs",
        ]:
            resp = self.bob_client.get(path)
            self.assertEqual(resp.status_code, 403, f"{path} should return 403 for non-admin")

    def test_admin_endpoints_allow_configured_admin(self):
        for path in [
            "/api/admin/stats",
            "/api/admin/users",
            "/api/admin/users/active",
            "/api/admin/requests",
            "/api/admin/reports",
            "/api/admin/user/1",
            "/api/logs",
        ]:
            resp = self.admin_client.get(path)
            self.assertEqual(resp.status_code, 200, f"{path} should return 200 for admin")

    def test_owner_can_access_own_task_status_and_logs(self):
        tid = self.alice_task_id
        self.assertEqual(self.alice_client.get(f"/api/status/{tid}").status_code, 200)
        self.assertEqual(self.alice_client.get(f"/api/logs/{tid}").status_code, 200)
        self.assertEqual(self.alice_client.get(f"/api/logs/{tid}/download").status_code, 200)

    def test_other_user_cannot_access_task_status_or_logs(self):
        tid = self.alice_task_id
        self.assertEqual(self.bob_client.get(f"/api/status/{tid}").status_code, 404)
        self.assertEqual(self.bob_client.get(f"/api/logs/{tid}").status_code, 404)
        self.assertEqual(self.bob_client.get(f"/api/logs/{tid}/download").status_code, 404)

    def test_admin_can_access_any_task_status_and_logs(self):
        tid = self.alice_task_id
        self.assertEqual(self.admin_client.get(f"/api/status/{tid}").status_code, 200)
        self.assertEqual(self.admin_client.get(f"/api/logs/{tid}").status_code, 200)
        self.assertEqual(self.admin_client.get(f"/api/logs/{tid}/download").status_code, 200)

    def test_ownership_enforced_after_in_memory_cache_cleared(self):
        tid = self.alice_task_id
        saved = web_main.tasks.pop(tid, None)
        try:
            self.assertEqual(self.alice_client.get(f"/api/status/{tid}").status_code, 200)
            self.assertEqual(self.bob_client.get(f"/api/status/{tid}").status_code, 404)
            self.assertEqual(self.bob_client.get(f"/api/logs/{tid}").status_code, 404)
        finally:
            if saved is not None:
                web_main.tasks[tid] = saved

    def test_invalid_or_traversal_task_id_returns_404(self):
        for bad_id in ["not-a-uuid", "..%2F..%2Fetc%2Fpasswd", str(uuid.uuid4())]:
            self.assertEqual(self.bob_client.get(f"/api/status/{bad_id}").status_code, 404)
            self.assertEqual(self.bob_client.get(f"/api/logs/{bad_id}").status_code, 404)
            self.assertEqual(self.bob_client.get(f"/api/logs/{bad_id}/download").status_code, 404)

    # ---- Generated report files (/output) ----

    def test_output_report_requires_authentication(self):
        resp = self.anon_client.get(f"/output/ZZTEST/report/{REPORT_NAME}")
        self.assertEqual(resp.status_code, 401)
        self.assertNotIn(REPORT_MARKER, resp.text)

    def test_owner_and_admin_can_open_report(self):
        for client in (self.alice_client, self.admin_client):
            resp = client.get(f"/output/ZZTEST/report/{REPORT_NAME}")
            self.assertEqual(resp.status_code, 200)
            self.assertIn(REPORT_MARKER, resp.text)

    def test_other_user_cannot_open_report(self):
        resp = self.bob_client.get(f"/output/ZZTEST/report/{REPORT_NAME}")
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(REPORT_MARKER, resp.text)

    def test_missing_report_file_returns_404(self):
        resp = self.alice_client.get("/output/ZZTEST/report/does_not_exist.html")
        self.assertEqual(resp.status_code, 404)

    def test_output_path_traversal_is_rejected(self):
        for path in [
            "/output/ZZTEST/..%2F..%2Fsecret.txt",
            "/output/ZZTEST/report%2F..%2F..%2F..%2Fsecret.txt",
            "/output/..%2Fsecret.txt/x",
        ]:
            for client in (self.alice_client, self.admin_client):
                resp = client.get(path)
                self.assertEqual(resp.status_code, 404, path)
                self.assertNotIn("outside output dir", resp.text)

    def test_report_listing_is_limited_to_owner(self):
        alice = self.alice_client.get("/api/reports/ZZTEST")
        self.assertEqual(alice.status_code, 200)
        self.assertIn(REPORT_NAME, alice.json()["reports"])

        # Same empty response as a ticker with no reports, so nothing leaks
        bob = self.bob_client.get("/api/reports/ZZTEST")
        self.assertEqual(bob.status_code, 200)
        self.assertEqual(bob.json()["reports"], [])


if __name__ == "__main__":
    unittest.main()
