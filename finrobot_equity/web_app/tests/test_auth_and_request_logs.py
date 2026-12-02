"""Email normalization and request log redaction tests for FinRobot Equity web app."""
import importlib
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func
from sqlalchemy.orm import sessionmaker

ADMIN_EMAIL = "admin@finrobot-test.local"
WEB_APP = "finrobot_equity.web_app"
_BOOTSTRAP_DIR = None


def _import_web_main():
    """Import the web app; if its database module is not loaded yet, bootstrap it on a temp SQLite file."""
    global _BOOTSTRAP_DIR
    if f"{WEB_APP}.database.connection" in sys.modules:
        return importlib.import_module(f"{WEB_APP}.main")
    # Kept until interpreter exit: other test modules imported later may share this engine
    _BOOTSTRAP_DIR = tempfile.TemporaryDirectory()
    bootstrap_url = f"sqlite:///{os.path.join(_BOOTSTRAP_DIR.name, 'bootstrap.db')}"
    with patch.dict(os.environ, {"DATABASE_URL": bootstrap_url}):
        return importlib.import_module(f"{WEB_APP}.main")


class _IsolatedWebAppTestCase(unittest.TestCase):
    """Runs the web app against a private temporary SQLite database, restored afterwards."""

    @classmethod
    def setUpClass(cls):
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls._patches = [patch.dict(os.environ, {"FINROBOT_ADMIN_EMAILS": ADMIN_EMAIL})]
        cls._patches[0].start()

        cls.web_main = _import_web_main()
        from finrobot_equity.web_app.database.models import Base

        cls.engine = create_engine(
            f"sqlite:///{os.path.join(cls._tmp_dir.name, 'test.db')}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=cls.engine)
        cls.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)

        logs_dir = os.path.join(cls._tmp_dir.name, "logs")
        os.makedirs(logs_dir, exist_ok=True)

        targets = [
            (f"{WEB_APP}.database.connection", "SessionLocal", cls.SessionLocal),
            (f"{WEB_APP}.auth", "SessionLocal", cls.SessionLocal),
            (f"{WEB_APP}.admin_routes", "SessionLocal", cls.SessionLocal),
            (f"{WEB_APP}.main", "SessionLocal", cls.SessionLocal),
            (f"{WEB_APP}.main", "LOGS_DIR", logs_dir),
        ]
        for module, attr, value in targets:
            p = patch(f"{module}.{attr}", value)
            p.start()
            cls._patches.append(p)

    @classmethod
    def tearDownClass(cls):
        for p in reversed(cls._patches):
            p.stop()
        cls.engine.dispose()
        cls._tmp_dir.cleanup()

    def client(self) -> TestClient:
        return TestClient(self.web_main.app)

    def register(self, client: TestClient, email: str, password: str, name: str):
        return client.post(
            "/api/auth/register",
            json={"email": email, "password": password, "name": name},
        )

    def login(self, client: TestClient, email: str, password: str):
        return client.post("/api/auth/login", json={"email": email, "password": password})


class TestEmailNormalization(_IsolatedWebAppTestCase):
    """Emails are normalized on entry and looked up case-insensitively."""
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        resp = TestClient(cls.web_main.app).post(
            "/api/auth/register",
            json={"email": ADMIN_EMAIL, "password": "AdminPass123!", "name": "Admin"},
        )
        assert resp.status_code == 200, resp.text

    def test_case_variant_of_admin_email_is_already_registered(self):
        for variant in ["Admin@finrobot-test.local", "ADMIN@FINROBOT-TEST.LOCAL", " admin@finrobot-test.local "]:
            resp = self.register(self.client(), variant, "OtherPass123!", "Other")
            self.assertEqual(resp.status_code, 400, f"{variant!r} should be rejected")
            self.assertIn("already registered", resp.json()["detail"])
            self.assertNotIn("session_id", resp.cookies)

        from finrobot_equity.web_app.database.models import User

        db = self.SessionLocal()
        try:
            count = db.query(User).filter(func.lower(User.email) == ADMIN_EMAIL).count()
        finally:
            db.close()
        self.assertEqual(count, 1)

    def test_case_variant_cannot_get_admin_access(self):
        client = self.client()
        self.register(client, "ADMIN@finrobot-test.local", "OtherPass123!", "Other")
        self.assertEqual(self.login(client, "ADMIN@finrobot-test.local", "OtherPass123!").status_code, 401)
        self.assertEqual(client.get("/api/admin/stats").status_code, 401)
        self.assertEqual(client.get("/api/logs").status_code, 401)

    def test_configured_admin_still_admin(self):
        from finrobot_equity.web_app.auth import is_admin

        client = self.client()
        self.assertEqual(self.login(client, ADMIN_EMAIL, "AdminPass123!").status_code, 200)
        self.assertEqual(client.get("/api/admin/stats").status_code, 200)
        self.assertTrue(is_admin({"email": ADMIN_EMAIL}))
        self.assertFalse(is_admin({"email": "bob@finrobot-test.local"}))

    def test_register_mixed_case_login_lowercase(self):
        resp = self.register(self.client(), "Carol.Mixed@Finrobot-Test.local", "CarolPass123!", "Carol")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["user"]["email"], "carol.mixed@finrobot-test.local")

        resp = self.login(self.client(), "carol.mixed@finrobot-test.local", "CarolPass123!")
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_register_lowercase_login_mixed_case(self):
        resp = self.register(self.client(), "dave@finrobot-test.local", "DavePass123!", "Dave")
        self.assertEqual(resp.status_code, 200, resp.text)

        resp = self.login(self.client(), " DAVE@Finrobot-Test.Local ", "DavePass123!")
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_existing_mixed_case_row_can_log_in_and_blocks_variants(self):
        from finrobot_equity.web_app.database import crud

        # A row stored before normalization was introduced keeps its original case
        db = self.SessionLocal()
        try:
            crud.create_user(db=db, email="Erin.Legacy@Finrobot-Test.local", password="ErinPass123!", name="Erin")
        finally:
            db.close()

        resp = self.login(self.client(), "erin.legacy@finrobot-test.local", "ErinPass123!")
        self.assertEqual(resp.status_code, 200, resp.text)
        resp = self.register(self.client(), "erin.legacy@finrobot-test.local", "OtherPass123!", "Other")
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main()
