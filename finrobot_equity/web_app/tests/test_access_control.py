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

# Redirect task logs into the temporary directory
web_main.LOGS_DIR = os.path.join(_TMP_DIR.name, "logs")
os.makedirs(web_main.LOGS_DIR, exist_ok=True)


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


if __name__ == "__main__":
    unittest.main()
