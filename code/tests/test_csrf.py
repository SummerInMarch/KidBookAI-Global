import os
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch


TEST_DB = Path(__file__).resolve().parents[2] / "data" / f"test_csrf_{uuid.uuid4().hex}.sqlite3"
os.environ["APP_ENV"] = "test"
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB.as_posix()}"
os.environ["MOCK_WECHAT_PAY"] = "true"
os.environ["MOCK_WECOM"] = "true"
os.environ["QUEUE_MODE"] = "thread"

from backend import app as app_module


def tearDownModule():
    app_module.app_db.engine.dispose()
    if TEST_DB.exists():
        TEST_DB.unlink()


class CsrfProtectionTest(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()

    def _csrf_headers(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'name="csrf-token"', page.data)
        with self.client.session_transaction() as session:
            return {"X-CSRF-Token": session["csrf_token"]}

    def test_session_write_without_token_is_rejected(self):
        self._csrf_headers()

        response = self.client.post("/api/web/account/random")

        self.assertEqual(response.status_code, 403)
        self.assertIn("CSRF", response.get_json()["error"])

    def test_session_write_with_token_is_accepted(self):
        response = self.client.post("/api/web/account/random", headers=self._csrf_headers())

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["success"])

    def test_svip_tech_support_email_is_only_returned_to_svip(self):
        with self.client.session_transaction() as session:
            session["web_user_id"] = 1

        with patch.object(app_module.entitlement_service, "get_for_user", return_value={"level": "svip"}):
            response = self.client.get("/api/web/svip-tech-support")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["email"], "488995771@qq.com")
        self.assertIn("请勿转发", data["notice"])

    def test_queued_recording_can_only_be_played_by_its_owner(self):
        user_id = app_module.app_db.ensure_user("web", f"recording-{uuid.uuid4().hex}")
        audio_dir = Path(app_module.DATA_DIR) / "voice_samples"
        audio_dir.mkdir(parents=True, exist_ok=True)
        audio_path = audio_dir / f"test_{uuid.uuid4().hex}.wav"
        audio_path.write_bytes(b"RIFFtest-audio")
        app_module.app_db.create_voice_clone_request(user_id, str(audio_path))
        try:
            with self.client.session_transaction() as session:
                session["web_user_id"] = user_id
            response = self.client.get("/api/web/voice-clone/recording")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, b"RIFFtest-audio")
            self.assertEqual(response.headers["Cache-Control"], "no-store, private")
            response.close()

            with self.client.session_transaction() as session:
                session["web_user_id"] = user_id + 1
            denied = self.client.get("/api/web/voice-clone/recording")
            self.assertEqual(denied.status_code, 404)
            denied.close()
        finally:
            if audio_path.exists():
                audio_path.unlink()
