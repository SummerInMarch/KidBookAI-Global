import io
import tempfile
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from backend import app as app_module
from backend.core.datastore import VoiceCloneRequest
from backend.explain.clone_queue import VoiceCloneQueue
from backend.payment.voice_clone_pricing import (
    VOICE_CLONE_BASE_CENTS,
    VOICE_CLONE_PRODUCT_CODE,
    voice_clone_offer,
)


class VoiceClonePricingTest(unittest.TestCase):
    def _web_client(self):
        client = app_module.app.test_client()
        self.assertEqual(client.get("/").status_code, 200)
        with client.session_transaction() as session:
            headers = {"X-CSRF-Token": session["csrf_token"]}
        self.assertEqual(client.post("/api/web/init", headers=headers).status_code, 200)
        with client.session_transaction() as session:
            return client, headers, session["web_user_id"]

    def test_vip_price_and_svip_discounts(self):
        self.assertEqual(voice_clone_offer("vip").amount_cents, 26900)
        self.assertEqual(voice_clone_offer("svip", 9000).amount_cents, 24210)
        self.assertEqual(voice_clone_offer("svip", 8000).amount_cents, 21520)
        self.assertEqual(voice_clone_offer("svip", 7000).amount_cents, 18830)
        self.assertEqual(VOICE_CLONE_BASE_CENTS, 26900)
        with self.assertRaises(ValueError):
            voice_clone_offer("normal")

    def test_vip_must_pay_before_uploading_a_sample(self):
        client, headers, user_id = self._web_client()
        app_module.app_db.grant_membership(user_id, "vip", 31)

        with patch.object(app_module, "ENABLE_VOICE_CLONE", True):
            locked = client.post(
                "/api/web/voice-clone",
                data={"audio": (io.BytesIO(b"test"), "sample.wav", "audio/wav")},
                content_type="multipart/form-data",
                headers=headers,
            )
        self.assertEqual(locked.status_code, 403)

        with (
            patch.object(app_module, "MOCK_WECHAT_PAY", True),
            patch.object(app_module, "WECHAT_PAY_ENABLED", True),
        ):
            purchased = client.post(
                "/api/web/voice-clone/order",
                json={"payment_provider": "wechat"},
                headers=headers,
            )
        self.assertEqual(purchased.status_code, 200)
        self.assertTrue(purchased.get_json()["purchased"])
        self.assertTrue(app_module.entitlement_service.has(user_id, "voice_clone"))
        self.assertTrue(app_module.app_db.has_paid_product(user_id, VOICE_CLONE_PRODUCT_CODE))

    def test_svip_discount_draw_is_single_use_and_result_is_stable(self):
        client, headers, user_id = self._web_client()
        app_module.app_db.grant_membership(user_id, "svip", 31)

        first = client.post("/api/web/voice-clone/discount-draw", headers=headers).get_json()
        second = client.post("/api/web/voice-clone/discount-draw", headers=headers).get_json()

        self.assertTrue(first["success"])
        self.assertTrue(first["drawn_once"])
        self.assertFalse(first["already_drawn"])
        self.assertTrue(second["already_drawn"])
        self.assertEqual(first["discount_bps"], second["discount_bps"])
        self.assertEqual(first["amount_cents"], second["amount_cents"])

    def test_reuses_pending_voice_clone_order(self):
        client, headers, user_id = self._web_client()
        app_module.app_db.grant_membership(user_id, "vip", 31)
        payment_link = SimpleNamespace(method="native", payment_url="https://example.test/pay", expires_in_seconds=300)
        with (
            patch.object(app_module, "MOCK_WECHAT_PAY", False),
            patch.object(app_module, "WECHAT_PAY_ENABLED", True),
            patch.object(app_module.web_payments, "create_web_payment", return_value=payment_link),
        ):
            first = client.post(
                "/api/web/voice-clone/order", json={"payment_provider": "wechat"}, headers=headers
            ).get_json()
            second = client.post(
                "/api/web/voice-clone/order", json={"payment_provider": "wechat"}, headers=headers
            ).get_json()

        self.assertFalse(first["reused_order"])
        self.assertTrue(second["reused_order"])
        self.assertEqual(first["order_no"], second["order_no"])
        self.assertEqual(
            app_module.app_db.get_pending_product_order(user_id, VOICE_CLONE_PRODUCT_CODE)["order_no"],
            first["order_no"],
        )

    def test_svip_is_processed_before_vip(self):
        db = app_module.app_db
        vip_user = db.ensure_user("web", f"clone-vip-{uuid.uuid4().hex}")
        svip_user = db.ensure_user("web", f"clone-svip-{uuid.uuid4().hex}")
        db.grant_membership(vip_user, "vip", 31)
        db.grant_membership(svip_user, "svip", 31)
        queue = VoiceCloneQueue(db, app_module.clone_service)
        try:
            with tempfile.TemporaryDirectory() as storage_dir:
                queue.enqueue(vip_user, b"vip", "VIP", storage_dir=storage_dir)
                queue.enqueue(svip_user, b"svip", "SVIP", storage_dir=storage_dir)
                queued = queue.db.list_voice_clone_requests(status="queued")
            user_ids = [row["user_id"] for row in queued]
            self.assertLess(user_ids.index(svip_user), user_ids.index(vip_user))
        finally:
            # 队列记录使用真实数据库；测试结束后清理，避免影响后续排队顺序。
            with db.session_scope() as session:
                session.query(VoiceCloneRequest).filter(
                    VoiceCloneRequest.user_id.in_([vip_user, svip_user])
                ).delete(synchronize_session=False)


if __name__ == "__main__":
    unittest.main()
