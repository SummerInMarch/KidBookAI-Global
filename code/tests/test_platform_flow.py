import os
import asyncio
import base64
import gzip
import io
import json
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse
from unittest.mock import ANY, patch
from sqlalchemy import select


TEST_DB = Path(__file__).resolve().parents[2] / "data" / f"test_{uuid.uuid4().hex}.sqlite3"
os.environ["APP_ENV"] = "dev"
os.environ["DATABASE_MODE"] = "legacy"
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB.as_posix()}"
os.environ["MOCK_WECHAT_PAY"] = "true"
os.environ["MOCK_WECOM"] = "true"
os.environ["QUEUE_MODE"] = "thread"
os.environ["INTERNAL_WEB_TOKEN"] = "test-internal-token"
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "change-me"
for index in range(5):
    os.environ[f"DEEPSEEK_API_KEY_{index}"] = "your_test_key"

from backend import app as app_module
from backend.core.task_execution import TaskExecutionLease
from backend.core.task_recovery import TaskRecoveryMonitor
from backend.core.operations import HealthChecker
from backend.core.privacy_retention import PrivacyRetentionService
from backend.core.rate_limit import RequestRateLimiter
from backend.core.time_utils import format_china_datetime
from backend.book.image_agent import ImageAgent
from backend.core.notifications import (
    AdminNotificationService,
    FeedbackNotificationService,
    FulfillmentNotificationService,
)
from backend.payment import get_book_price
from backend.payment import AlipayNotification
from backend.payment import payment_service
from backend.payment.payment_service import WeChatPayService
from backend.explain import asr_protocol
from backend.explain import asr_service as asr_service_module
from backend.explain import clone_service as clone_service_module
from backend.explain import tts_service as tts_service_module
from backend.explain import voices
from backend.explain.tts_service import TtsService
from backend.payment import membership_pricing
from backend.payment import voice_slot_pricing as slot_pricing
from backend.user import EntitlementService
from backend.core.redaction import redact_text
from backend.user.sms_service import PhoneVerificationService
from backend.core.queue_service import GenerationQueue
from backend.core.datastore import Asset, BookTask, FlowerCoupon
from backend.book.reader_service import BookReaderService
from backend.book.book_service import BookGenerationService
from backend.book.generate_book import _extract_generated_book_title
from backend.book.education import validate_education_script
from backend.book.script_agent import ScriptAgent
from backend.book.storyboard_agent import StoryboardAgent
from backend.chat.chat_agent import ChatAgent

# app.py 通过 sys.path 注入以 `api.miniapp` 加载了这个模块，若在此写
# `from backend.api import miniapp` 会得到**另一个**模块对象，patch 不到运行中的那份。
api_miniapp = sys.modules["api.miniapp"]
api_production = sys.modules["api.production_api"]


def tearDownModule():
    """所有测试类跑完再清库。

    原先这段在 PlatformFlowTest.tearDownClass 里，而 unittest 按类名字母序执行，
    排在它之后的测试类会拿到一个已被删除的数据库。
    """
    app_module.app_db.engine.dispose()
    if TEST_DB.exists():
        TEST_DB.unlink()


class StoryboardValidationTest(unittest.TestCase):
    def test_removed_photo_is_no_longer_in_the_generation_session(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_id = "remove-photo-test"
            upload_dir = Path(temp_dir) / "chat_uploads" / session_id
            upload_dir.mkdir(parents=True)
            photo_path = upload_dir / "portrait.png"
            photo_path.write_bytes(b"test-image")

            agent = ChatAgent()
            agent.session_dir = str(Path(temp_dir) / "chat_sessions")
            Path(agent.session_dir).mkdir()
            with (
                patch("backend.chat.chat_agent.BASE_DIR", temp_dir),
                patch("backend.chat.chat_agent.DATA_DIR", temp_dir),
            ):
                agent.add_photo(session_id, str(photo_path))
                self.assertTrue(agent.remove_photo(session_id, "portrait.png"))

            self.assertFalse(photo_path.exists())
            self.assertEqual(agent.get_photo_references(session_id), [])

    def test_extracts_deepseek_generated_book_title(self):
        script = "【绘本标题】月亮邮局的勇气信\n【场景1】\n【标题1】出发"

        self.assertEqual(_extract_generated_book_title(script), "月亮邮局的勇气信")

    def test_ignores_scene_titles_when_book_title_is_missing(self):
        script = "【场景1】\n【标题1】月亮邮局"

        self.assertEqual(_extract_generated_book_title(script), "")

    def test_generated_title_is_persisted_for_cover_display(self):
        class FakeDatabase:
            def __init__(self):
                self.input_data = {"child_name": "乐乐", "book_title": ""}

            def get_book_task(self, task_id):
                return {"task_id": task_id, "input": self.input_data}

            def update_book_task(self, task_id, **fields):
                self.input_data = fields["input_data"]

        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoint_dir = Path(temp_dir) / "task-title" / "sessions"
            checkpoint_dir.mkdir(parents=True)
            (checkpoint_dir / "checkpoint.json").write_text(
                json.dumps({"book_title": "月亮邮局的勇气信"}, ensure_ascii=False),
                encoding="utf-8",
            )
            service = BookGenerationService.__new__(BookGenerationService)
            service.db = FakeDatabase()
            with patch("backend.book.book_service.DATA_DIR", temp_dir):
                service._persist_generated_book_title("task-title")

        self.assertEqual(service.db.input_data["book_title"], "月亮邮局的勇气信")

    def test_parser_keeps_text_when_model_uses_variant_text_labels(self):
        script = """【场景1】
【标题1】第一页
【画面1】小朋友坐在窗边看泡泡。
【文字1】第一段正文。
【场景2】
【标题2】第二页
【画面2】小朋友追着泡泡跑。
【文字1】第二段正文。
【场景3】
【标题3】第三页
【画面3】小朋友在草地上微笑。
【场景文本】第三段正文。"""

        pages = StoryboardAgent().parse(script, "儿童绘本风格")

        self.assertEqual([page["text"] for page in pages], ["第一段正文。", "第二段正文。", "第三段正文。"])
        self.assertFalse(StoryboardAgent.validate_pages(pages))
        self.assertTrue(all("嵌入正文文字" in page["image_prompt"] for page in pages))

    def test_validator_rejects_scene_with_empty_body_before_image_generation(self):
        pages = [{
            "page_num": 1,
            "image_desc": "一幅画面",
            "image_prompt": "一幅画面，嵌入标题文字",
            "text": "",
        }]

        self.assertIn("第1页场景1缺少正文", StoryboardAgent.validate_pages(pages))


class AdminAnalyticsTest(unittest.TestCase):
    def _admin_headers(self):
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        return {"Authorization": f"Basic {credentials}"}

    def test_dashboard_and_customer_aggregates_keep_customer_data_minimal(self):
        user_id = app_module.app_db.ensure_user("web", f"analytics-{uuid.uuid4().hex}")
        order_id = app_module.app_db.create_order(
            user_id=user_id,
            status="pending_payment",
            amount_cents=12990,
            provider="alipay",
            product_code="book_generation",
        )
        app_module.app_db.mark_order_paid(order_id, "analytics-paid")
        app_module.app_db.touch_user_activity(user_id)

        dashboard = app_module.app_db.get_admin_dashboard()
        customers = app_module.app_db.list_admin_customers(sort="spend")
        customer = next(item for item in customers["customers"] if item["id"] == user_id)

        self.assertGreaterEqual(dashboard["online_users"], 1)
        self.assertGreaterEqual(dashboard["user_segments"]["visitors"], 1)
        self.assertGreaterEqual(dashboard["user_segments"]["paid"], 1)
        self.assertGreaterEqual(dashboard["revenue_today_cents"], 12990)
        self.assertEqual(customer["spend_cents"], 12990)
        self.assertEqual(customer["paid_order_count"], 1)
        self.assertNotIn("phone", customer)
        self.assertNotIn("display_name", customer)

    def test_dashboard_user_segments_distinguish_guest_registered_and_paid_users(self):
        guest_id = app_module.app_db.ensure_user("web", f"guest-{uuid.uuid4().hex}")
        account_id = app_module.app_db.ensure_user("account", f"account-{uuid.uuid4().hex}")
        order_id = app_module.app_db.create_order(
            user_id=account_id,
            status="pending_payment",
            amount_cents=5990,
            provider="alipay",
            product_code="book_generation",
        )
        app_module.app_db.mark_order_paid(order_id, "segmentation-paid")

        dashboard = app_module.app_db.get_admin_dashboard()
        guest_detail = app_module.app_db.get_admin_dashboard_detail("visitor_users")
        registered_detail = app_module.app_db.get_admin_dashboard_detail("registered_users")
        paid_detail = app_module.app_db.get_admin_dashboard_detail("paid_users")

        self.assertGreaterEqual(dashboard["user_segments"]["visitors"], 1)
        self.assertGreaterEqual(dashboard["user_segments"]["registered"], 1)
        self.assertGreaterEqual(dashboard["user_segments"]["paid"], 1)
        self.assertIn(guest_id, [item["user_id"] for item in guest_detail["items"]])
        self.assertIn(account_id, [item["user_id"] for item in registered_detail["items"]])
        self.assertIn(account_id, [item["user_id"] for item in paid_detail["items"]])

    def test_today_registrations_only_count_created_accounts(self):
        guest_id = app_module.app_db.ensure_user("web", f"today-guest-{uuid.uuid4().hex}")
        account_id = app_module.app_db.ensure_user("account", f"today-account-{uuid.uuid4().hex}")

        dashboard = app_module.app_db.get_admin_dashboard()
        detail = app_module.app_db.get_admin_dashboard_detail("registrations_today")
        registered_ids = [item["user_id"] for item in detail["items"]]

        self.assertGreaterEqual(dashboard["registrations_today"], 1)
        self.assertIn(account_id, registered_ids)
        self.assertNotIn(guest_id, registered_ids)

    def test_failed_voice_clone_request_can_be_requeued_once(self):
        user_id = app_module.app_db.ensure_user("web", f"retry-clone-{uuid.uuid4().hex}")
        request = app_module.app_db.create_voice_clone_request(
            user_id=user_id,
            voice_name="测试声音",
            audio_path="/tmp/retry-clone.wav",
            audio_format="wav",
            reference_text="测试文本",
        )
        app_module.app_db.update_voice_clone_request(
            request["id"], status="failed", error_message="测试失败"
        )

        self.assertTrue(app_module.app_db.retry_failed_voice_clone_request(request["id"]))
        retried = app_module.app_db.get_voice_clone_request(user_id)
        self.assertEqual(retried["status"], "queued")
        self.assertEqual(retried["error_message"], "")
        self.assertFalse(app_module.app_db.retry_failed_voice_clone_request(request["id"]))

    def test_admin_analytics_pages_require_admin_authentication(self):
        client = app_module.app.test_client()
        self.assertEqual(client.get("/internal/admin/operations-dashboard").status_code, 401)
        self.assertEqual(
            client.get("/internal/admin/operations-dashboard", headers=self._admin_headers()).status_code,
            200,
        )
        self.assertEqual(
            client.get("/internal/admin/customers", headers=self._admin_headers()).status_code,
            200,
        )

    def test_admin_can_create_account_without_phone(self):
        client = app_module.app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["csrf_token"] = "admin-create-user-csrf"
        headers = {**self._admin_headers(), "X-CSRF-Token": "admin-create-user-csrf"}
        account = f"admin-created-{uuid.uuid4().hex[:12]}"
        response = client.post(
            "/api/admin/users",
            json={"account": account, "password": "secret123"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 201)
        user_id = response.get_json()["user"]["id"]
        self.assertEqual(app_module.app_db.get_user_account_id(user_id), account)
        self.assertIsNone(app_module.app_db.get_identity_user("phone", ""))

    def test_admin_time_format_uses_beijing_time_for_legacy_utc_rows(self):
        self.assertEqual(
            format_china_datetime(datetime(2026, 8, 12, 5, 49, 20)),
            "2026-08-12 13:49:20",
        )

    def test_dashboard_lists_pending_payment_orders_and_order_page_can_open_one(self):
        user_id = app_module.app_db.ensure_user("web", f"pending-dashboard-{uuid.uuid4().hex}")
        order_id = app_module.app_db.create_order(
            user_id=user_id,
            status="pending_payment",
            amount_cents=7990,
            provider="alipay",
            product_code="book_generation",
        )

        dashboard = app_module.app_db.get_admin_dashboard()
        pending = next(item for item in dashboard["pending_payments"] if item["id"] == order_id)
        client = app_module.app.test_client()

        self.assertEqual(pending["amount_cents"], 7990)
        self.assertGreaterEqual(dashboard["funnel"]["pending_payment"], 1)
        response = client.get(f"/internal/admin/orders?order_id={order_id}", headers=self._admin_headers())
        self.assertEqual(response.status_code, 200)
        self.assertIn(str(order_id), response.get_data(as_text=True))


class PlatformFlowTest(unittest.TestCase):
    @staticmethod
    def _register_phone_account(client, phone: str, password: str = "secret123"):
        """Register through the phone-verification flow without sending a real SMS."""
        with patch.object(app_module.phone_verification_service, "verify_code", return_value=True):
            return client.post(
                "/api/web/register",
                json={
                    "phone": phone,
                    "verification_code": "123456",
                    "password": password,
                    "privacy_consent": True,
                },
            )

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()

    def test_pricing(self):
        self.assertEqual(get_book_price(12).amount_cents, 10)
        self.assertEqual(get_book_price(20).amount_cents, 10)
        self.assertEqual(get_book_price(32).amount_cents, 10)
        self.assertEqual(get_book_price(50).amount_cents, 10)
        self.assertEqual(get_book_price(20, edition="physical", binding_type="wireless").amount_cents, 10)
        self.assertEqual(get_book_price(32, edition="physical", binding_type="butterfly").amount_cents, 10)
        self.assertEqual(get_book_price(50, edition="physical", binding_type="butterfly").amount_cents, 10)
        with self.assertRaises(ValueError):
            get_book_price(51)
    def test_notification_service_imports_directly_from_code_root(self):
        code_root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "from backend.core.notifications import "
                    "FulfillmentNotificationService; print('ok')"
                ),
            ],
            cwd=code_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")

    def test_wecom_webhook_requires_explicit_success_response(self):
        notifier = FulfillmentNotificationService(app_module.app_db)
        response = unittest.mock.Mock()
        response.content = b"{}"
        response.json.return_value = {}
        with (
            patch("backend.core.notifications.WECOM_ORDER_WEBHOOK_URL", "https://example.test/hook"),
            patch("backend.core.notifications.MOCK_WECOM", False),
            patch("backend.core.notifications.requests.post", return_value=response),
        ):
            self.assertFalse(notifier._send_text("test"))

        response.content = b'{"errcode": 0, "errmsg": "ok"}'
        response.json.return_value = {"errcode": 0, "errmsg": "ok"}
        with (
            patch("backend.core.notifications.WECOM_ORDER_WEBHOOK_URL", "https://example.test/hook"),
            patch("backend.core.notifications.MOCK_WECOM", False),
            patch("backend.core.notifications.requests.post", return_value=response),
        ):
            self.assertTrue(notifier._send_text("test"))
        self.assertEqual(get_book_price(30, edition="physical").amount_cents, 19990)
        self.assertEqual(get_book_price(31, edition="physical").amount_cents, 20390)
        self.assertEqual(get_book_price(50, edition="physical").amount_cents, 27990)
        with self.assertRaises(ValueError):
            get_book_price(51)

    def test_generation_checkout_has_no_hourly_six_order_limit(self):
        with app_module.app.test_request_context("/api/web/generate", method="POST"):
            scope, limit, window = app_module._request_limit_rule("/api/web/generate")
        self.assertEqual(scope, "default")
        self.assertEqual(limit, app_module.RATE_LIMIT_DEFAULT_PER_MINUTE)
        self.assertEqual(window, 60)

    def test_failure_and_feedback_notifications_use_separate_webhooks(self):
        response = unittest.mock.Mock()
        response.content = b'{"errcode": 0, "errmsg": "ok"}'
        response.json.return_value = {"errcode": 0, "errmsg": "ok"}

        db = unittest.mock.Mock()
        db.create_admin_alert.return_value = 42
        failure = AdminNotificationService(db)
        feedback = FeedbackNotificationService()
        with (
            patch("backend.core.notifications.WECOM_FAILURE_WEBHOOK_URL", "https://example.test/failure"),
            patch("backend.core.notifications.WECOM_FEEDBACK_WEBHOOK_URL", "https://example.test/feedback"),
            patch("backend.core.notifications.MOCK_WECOM", False),
            patch("backend.core.notifications.requests.post", return_value=response) as post,
        ):
            self.assertEqual(failure.order_failed(9, 3, "支付服务未就绪"), 42)
            self.assertTrue(feedback.customer_feedback(8, 3, "kidbook_parent", "希望增加夜间模式", "13800000000", "网页端"))

        self.assertEqual(post.call_count, 2)
        first_content = post.call_args_list[0].kwargs["json"]["text"]["content"]
        second_content = post.call_args_list[1].kwargs["json"]["text"]["content"]
        self.assertIn("【订单处理失败】", first_content)
        self.assertIn("【用户意见反馈】", second_content)
        self.assertIn("用户账号：kidbook_parent（ID：3）", second_content)

    def test_service_health_notification_explains_failed_dependency(self):
        response = unittest.mock.Mock()
        response.content = b'{"errcode": 0, "errmsg": "ok"}'
        response.json.return_value = {"errcode": 0, "errmsg": "ok"}
        db = unittest.mock.Mock()
        db.create_admin_alert.return_value = 73
        report = SimpleNamespace(
            status="degraded",
            as_dict=lambda: {"services": {"redis": {"status": "error", "error": "ConnectionError"}}},
        )
        with (
            patch("backend.core.notifications.WECOM_SERVICE_HEALTH_WEBHOOK_URL", "https://example.test/health"),
            patch("backend.core.notifications.MOCK_WECOM", False),
            patch("backend.core.notifications.requests.post", return_value=response) as post,
        ):
            AdminNotificationService(db).operational_health_changed(report)

        content = post.call_args.kwargs["json"]["text"]["content"]
        self.assertIn("【后台服务异常】", content)
        self.assertIn("Redis 队列：ConnectionError", content)
        self.assertIn("检查 Redis 服务", content)

    def test_web_home_is_public(self):
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_legal_pages_are_public(self):
        for document in ("privacy", "agreement", "children", "data-rights"):
            response = self.client.get(f"/legal/{document}")
            self.assertEqual(response.status_code, 200)
            self.assertIn("杭州萨摩智能科技有限公司", response.get_data(as_text=True))

    def test_alipay_notify_checks_amount_and_is_idempotent_for_membership(self):
        user_id = app_module.app_db.ensure_user("web", f"alipay-{uuid.uuid4().hex}")
        order_id = app_module.app_db.create_order(
            user_id=user_id,
            status="pending_payment",
            amount_cents=1990,
            provider="alipay",
            product_code="vip_monthly",
            metadata={"source": "web", "payment_provider": "alipay"},
        )
        order = app_module.app_db.get_order(order_id)
        trade_no = f"ali-{uuid.uuid4().hex}"
        bad = AlipayNotification(
            order_no=order["order_no"],
            trade_no=trade_no,
            trade_status="TRADE_SUCCESS",
            total_amount=Decimal("0.01"),
            raw={"trade_no": trade_no, "trade_status": "TRADE_SUCCESS", "total_amount": "0.01"},
        )
        good = AlipayNotification(
            order_no=order["order_no"],
            trade_no=trade_no,
            trade_status="TRADE_SUCCESS",
            total_amount=Decimal("19.90"),
            raw={"trade_no": trade_no, "trade_status": "TRADE_SUCCESS", "total_amount": "19.90"},
        )

        with (
            patch.object(api_production, "ALIPAY_ENABLED", True),
            patch.object(api_production.AlipayService, "parse_notification", side_effect=[bad, good, good]),
        ):
            rejected = self.client.post("/api/payments/alipay/notify", data={"signed": "payload"})
            self.assertEqual(rejected.status_code, 400)
            self.assertEqual(app_module.app_db.get_order(order_id)["status"], "pending_payment")

            accepted = self.client.post("/api/payments/alipay/notify", data={"signed": "payload"})
            self.assertEqual(accepted.status_code, 200)
            self.assertEqual(accepted.get_data(as_text=True), "success")
            first_expiry = app_module.app_db.get_membership(user_id)["expires_at"]

            duplicate = self.client.post("/api/payments/alipay/notify", data={"signed": "payload"})
            self.assertEqual(duplicate.status_code, 200)
            self.assertEqual(app_module.app_db.get_membership(user_id)["expires_at"], first_expiry)

    def test_web_registration_requires_legal_consent(self):
        response = self.client.post(
            "/api/web/register",
            json={"account": f"no-consent-{uuid.uuid4().hex}", "password": "secret123"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("同意", response.get_json()["error"])

    def test_svip_tech_support_qrcode_requires_svip(self):
        user_id = app_module.app_db.ensure_user("test", f"svip-support-{uuid.uuid4().hex}")
        client = app_module.app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["web_user_id"] = user_id

        self.assertEqual(client.get("/api/web/svip-tech-support-qrcode").status_code, 403)
        app_module.app_db.grant_membership(user_id, "svip", 30)
        response = client.get("/api/web/svip-tech-support-qrcode")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/jpeg")
        response.close()

    def test_web_register_rejects_existing_phone(self):
        client = app_module.app.test_client()
        phone = f"139{uuid.uuid4().int % 100_000_000:08d}"
        first = self._register_phone_account(client, phone)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.get_json()["success"])
        self.assertRegex(first.get_json()["account"], r"^[0-9]{8}$")

        second = self._register_phone_account(client, phone, "secret456")
        self.assertEqual(second.status_code, 409)
        self.assertIn("手机号已注册", second.get_json()["error"])

    def test_password_accounts_can_log_in_on_web_and_miniapp(self):
        app_module.rate_limiter._memory.clear()
        self.addCleanup(app_module.rate_limiter._memory.clear)
        client = app_module.app.test_client()
        web_registered = self._register_phone_account(
            client, f"139{uuid.uuid4().int % 100_000_000:08d}"
        )
        self.assertEqual(web_registered.status_code, 200)
        web_account = web_registered.get_json()["account"]

        mini_login = client.post(
            "/api/miniapp/account/login",
            json={"account": web_account, "password": "secret123"},
        )
        self.assertEqual(mini_login.status_code, 200)
        self.assertEqual(mini_login.get_json()["user"]["id"], web_registered.get_json()["user_id"])

        mini_account = f"shared-mini-{uuid.uuid4().hex[:10]}"
        mini_registered = client.post(
            "/api/miniapp/account/register",
            json={"account": mini_account, "password": "secret123"},
        )
        self.assertEqual(mini_registered.status_code, 201)
        client.post("/api/web/logout")
        web_login = client.post(
            "/api/web/login",
            json={"account": mini_account, "password": "secret123"},
        )
        self.assertEqual(web_login.status_code, 200)
        self.assertEqual(web_login.get_json()["user_id"], mini_registered.get_json()["user"]["id"])

    def test_miniapp_phone_binding_and_password_reset(self):
        """小程序绑定的手机号可用于独立的短信找回密码流程。"""
        client = app_module.app.test_client()
        account = f"mini-security-{uuid.uuid4().hex[:10]}"
        registered = client.post(
            "/api/miniapp/account/register",
            json={"account": account, "password": "old-secret"},
        )
        self.assertEqual(registered.status_code, 201)
        headers = {"Authorization": f"Bearer {registered.get_json()['token']}"}
        phone = f"137{uuid.uuid4().int % 100_000_000:08d}"
        with patch.object(app_module.phone_verification_service, "send_code") as send_code:
            sent = client.post(
                "/api/miniapp/account/phone/send-code",
                json={"phone": phone, "purpose": "bind_phone"},
                headers=headers,
            )
        self.assertEqual(sent.status_code, 200)
        send_code.assert_called_once()
        with patch.object(app_module.phone_verification_service, "verify_code", return_value=True):
            bound = client.post(
                "/api/miniapp/account/phone/bind",
                json={"phone": phone, "verification_code": "123456"},
                headers=headers,
            )
        self.assertEqual(bound.status_code, 200)
        self.assertTrue(client.get("/api/miniapp/account/security", headers=headers).get_json()["has_phone"])

        with patch.object(app_module.phone_verification_service, "verify_code", return_value=True):
            reset = client.post(
                "/api/miniapp/account/password/reset",
                json={"phone": phone, "verification_code": "123456", "new_password": "new-secret"},
            )
        self.assertEqual(reset.status_code, 200)
        login = client.post("/api/miniapp/account/login", json={"account": account, "password": "new-secret"})
        self.assertEqual(login.status_code, 200)

    def test_web_random_account_is_numeric_and_available(self):
        client = app_module.app.test_client()
        first = client.post("/api/web/account/random")
        self.assertEqual(first.status_code, 200)
        account = first.get_json()["account"]
        self.assertFalse(app_module.app_db.get_identity_user("account", account))
        self.assertRegex(account, r"^[0-9]{8}$")

        registered = self._register_phone_account(client, f"139{uuid.uuid4().int % 100_000_000:08d}")
        self.assertEqual(registered.status_code, 200)

        second = client.post("/api/web/account/random")
        self.assertEqual(second.status_code, 200)
        self.assertNotEqual(second.get_json()["account"], account)
        self.assertFalse(app_module.app_db.get_identity_user("account", second.get_json()["account"]))

    def test_legacy_custom_account_identity_migrates_to_unified_account(self):
        account = f"legacy-account-{uuid.uuid4().hex[:10]}"
        user_id = app_module.app_db.ensure_user("web_custom", account)
        app_module.app_db._migrate_legacy_account_identities()
        self.assertFalse(app_module.app_db.get_identity_user("web_custom", account))
        self.assertEqual(app_module.app_db.get_account_user(account)["id"], user_id)

    def test_web_password_change_accepts_current_password(self):
        client = app_module.app.test_client()
        registered = self._register_phone_account(
            client, f"139{uuid.uuid4().int % 100_000_000:08d}", "old-secret"
        )
        self.assertEqual(registered.status_code, 200)
        account = registered.get_json()["account"]

        rejected = client.post(
            "/api/web/user/password",
            json={
                "verification_method": "password",
                "old_password": "wrong-secret",
                "new_password": "new-secret",
            },
        )
        self.assertEqual(rejected.status_code, 401)

        changed = client.post(
            "/api/web/user/password",
            json={
                "verification_method": "password",
                "old_password": "old-secret",
                "new_password": "new-secret",
            },
        )
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.get_json()["verification_method"], "password")

        client.post("/api/web/logout")
        old_login = client.post(
            "/api/web/login",
            json={"type": "custom", "account": account, "password": "old-secret"},
        )
        self.assertEqual(old_login.status_code, 401)
        new_login = client.post(
            "/api/web/login",
            json={"type": "custom", "account": account, "password": "new-secret"},
        )
        self.assertEqual(new_login.status_code, 200)

    def test_internal_test_account_cannot_change_or_reset_password(self):
        client = app_module.app.test_client()
        phone = f"139{uuid.uuid4().int % 100_000_000:08d}"
        registered = self._register_phone_account(client, phone, "old-secret")
        self.assertEqual(registered.status_code, 200)
        account_id = client.post("/api/web/user/account-id", json={"account": "520"})
        self.assertEqual(account_id.status_code, 200)

        changed = client.post(
            "/api/web/user/password",
            json={
                "verification_method": "password",
                "old_password": "old-secret",
                "new_password": "new-secret",
            },
        )
        self.assertEqual(changed.status_code, 403)
        self.assertEqual(changed.get_json()["error"], "内测账号禁止修改密码")

        with patch.object(app_module.phone_verification_service, "send_code") as send_code:
            sent = client.post(
                "/api/web/phone/send-code",
                json={"purpose": "change_password", "phone": phone},
            )
        self.assertEqual(sent.status_code, 403)
        send_code.assert_not_called()

        client.post("/api/web/logout")
        with patch.object(app_module.phone_verification_service, "send_code") as send_code:
            sent = client.post(
                "/api/web/phone/send-code",
                json={"purpose": "reset_password", "phone": phone},
            )
        self.assertEqual(sent.status_code, 403)
        send_code.assert_not_called()

        with patch.object(app_module.phone_verification_service, "verify_code", return_value=True) as verify_code:
            reset = client.post(
                "/api/web/password/reset",
                json={"phone": phone, "verification_code": "123456", "new_password": "new-secret"},
            )
        self.assertEqual(reset.status_code, 403)
        verify_code.assert_not_called()

        login = client.post("/api/web/login", json={"account": "520", "password": "old-secret"})
        self.assertEqual(login.status_code, 200)

    def test_web_password_can_only_be_changed_once_every_30_days(self):
        client = app_module.app.test_client()
        registered = self._register_phone_account(
            client, f"139{uuid.uuid4().int % 100_000_000:08d}", "old-secret"
        )
        self.assertEqual(registered.status_code, 200)

        changed = client.post(
            "/api/web/user/password",
            json={
                "verification_method": "password",
                "old_password": "old-secret",
                "new_password": "new-secret",
            },
        )
        self.assertEqual(changed.status_code, 200)

        blocked = client.post(
            "/api/web/user/password",
            json={
                "verification_method": "password",
                "old_password": "new-secret",
                "new_password": "another-secret",
            },
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.get_json()["error"], "密码每30天仅可修改一次")
        self.assertIn("next_change_at", blocked.get_json())

    def test_web_password_change_uses_bound_phone(self):
        client = app_module.app.test_client()
        phone = f"139{uuid.uuid4().int % 100_000_000:08d}"
        registered = self._register_phone_account(
            client, phone, "old-secret"
        )
        self.assertEqual(registered.status_code, 200)
        account = registered.get_json()["account"]

        with patch.object(app_module.phone_verification_service, "send_code") as send_code:
            sent = client.post(
                "/api/web/phone/send-code",
                json={"purpose": "change_password", "phone": "13800000000"},
            )
        self.assertEqual(sent.status_code, 200)
        self.assertEqual(sent.get_json()["masked_phone"], f"{phone[:3]}****{phone[-4:]}")
        self.assertEqual(send_code.call_args.args[:2], (phone, "change_password"))

        with patch.object(app_module.phone_verification_service, "verify_code", return_value=True) as verify_code:
            changed = client.post(
                "/api/web/user/password",
                json={
                    "verification_method": "sms",
                    "verification_code": "123456",
                    "new_password": "sms-secret",
                },
            )
        self.assertEqual(changed.status_code, 200)
        verify_code.assert_called_once_with(phone, "change_password", "123456")

        client.post("/api/web/logout")
        login = client.post(
            "/api/web/login",
            json={"type": "custom", "account": account, "password": "sms-secret"},
        )
        self.assertEqual(login.status_code, 200)

    def test_web_registration_binds_verified_phone(self):
        app_module.rate_limiter._memory.clear()
        self.addCleanup(app_module.rate_limiter._memory.clear)
        client = app_module.app.test_client()
        phone = f"137{uuid.uuid4().int % 100_000_000:08d}"
        registered = self._register_phone_account(client, phone)
        self.assertEqual(registered.status_code, 200)
        self.assertEqual(app_module.app_db.get_user(registered.get_json()["user_id"])["phone"], phone)

    def test_web_phone_binding_requires_sms_to_transfer_from_another_account(self):
        app_module.rate_limiter._memory.clear()
        self.addCleanup(app_module.rate_limiter._memory.clear)
        phone = f"137{uuid.uuid4().int % 100_000_000:08d}"
        owner_client = app_module.app.test_client()
        owner = self._register_phone_account(owner_client, phone)
        self.assertEqual(owner.status_code, 200)
        owner_id = owner.get_json()["user_id"]
        owner_account = owner.get_json()["account"]

        target_client = app_module.app.test_client()
        target = self._register_phone_account(
            target_client, f"136{uuid.uuid4().int % 100_000_000:08d}"
        )
        self.assertEqual(target.status_code, 200)
        target_id = target.get_json()["user_id"]
        occupied = target_client.post("/api/web/user/bind-phone", json={"phone": phone})
        self.assertEqual(occupied.status_code, 409)
        self.assertTrue(occupied.get_json()["requires_verification"])
        self.assertEqual(occupied.get_json()["bound_account"], owner_account)

        with patch.object(app_module.phone_verification_service, "send_code") as send_code:
            sent = target_client.post("/api/web/phone/send-code", json={"phone": phone, "purpose": "transfer_phone"})
        self.assertEqual(sent.status_code, 200)
        send_code.assert_called_once_with(phone, "transfer_phone", ANY)
        with patch.object(app_module.phone_verification_service, "verify_code", return_value=True) as verify_code:
            transferred = target_client.post(
                "/api/web/user/bind-phone", json={"phone": phone, "verification_code": "123456"}
            )
        self.assertEqual(transferred.status_code, 200)
        self.assertTrue(transferred.get_json()["transferred"])
        verify_code.assert_called_once_with(phone, "transfer_phone", "123456")
        self.assertEqual(app_module.app_db.get_identity_user("phone", phone)["id"], target_id)
        self.assertEqual(app_module.app_db.get_user(owner_id)["phone"], "")
        self.assertEqual(app_module.app_db.get_user(target_id)["phone"], phone)

    def test_web_login_supports_bound_phone_and_requires_password(self):
        app_module.rate_limiter._memory.clear()
        self.addCleanup(app_module.rate_limiter._memory.clear)
        client = app_module.app.test_client()
        phone = f"136{uuid.uuid4().int % 100_000_000:08d}"
        registered = self._register_phone_account(client, phone)
        self.assertEqual(registered.status_code, 200)
        account = registered.get_json()["account"]

        client.post("/api/web/logout")
        empty_password = client.post("/api/web/login", json={"account": account, "password": ""})
        self.assertEqual(empty_password.status_code, 400)
        phone_login = client.post("/api/web/login", json={"account": phone, "password": "secret123"})
        self.assertEqual(phone_login.status_code, 200)

    def test_web_login_prefers_phone_for_eleven_digits(self):
        app_module.rate_limiter._memory.clear()
        self.addCleanup(app_module.rate_limiter._memory.clear)
        client = app_module.app.test_client()
        phone = f"135{uuid.uuid4().int % 100_000_000:08d}"
        registered = self._register_phone_account(client, phone)
        self.assertEqual(registered.status_code, 200)
        client.post("/api/web/logout")
        response = client.post("/api/web/login", json={"account": phone, "password": "secret123"})
        self.assertEqual(response.status_code, 200)

    def test_web_account_id_can_be_updated_and_used_for_login(self):
        client = app_module.app.test_client()
        phone = f"135{uuid.uuid4().int % 100_000_000:08d}"
        registered = self._register_phone_account(client, phone)
        self.assertEqual(registered.status_code, 200)
        account_id = f"{uuid.uuid4().int % 9_000_000 + 1_000_000:07d}"

        updated = client.post("/api/web/user/account-id", json={"account": account_id})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.get_json()["account"], account_id)
        self.assertEqual(client.get("/api/web/user/me").get_json()["user"]["account"], account_id)

        client.post("/api/web/logout")
        by_account = client.post("/api/web/login", json={"account": account_id, "password": "secret123"})
        self.assertEqual(by_account.status_code, 200)
        client.post("/api/web/logout")
        by_phone = client.post("/api/web/login", json={"account": phone, "password": "secret123"})
        self.assertEqual(by_phone.status_code, 200)

    def test_admin_customer_search_supports_phone_without_displaying_it(self):
        client = app_module.app.test_client()
        phone = f"138{uuid.uuid4().int % 100_000_000:08d}"
        registered = self._register_phone_account(client, phone)
        self.assertEqual(registered.status_code, 200)

        response = client.get(
            f"/internal/admin/customers?query_type=phone&q={phone}",
            headers=self._admin_headers(),
        )
        self.assertEqual(response.status_code, 200)
        page = app_module.app_db.list_admin_customers(query=phone, query_type="phone")
        self.assertEqual(page["total"], 1)
        self.assertNotIn(phone, response.get_data(as_text=True))

    def test_web_password_reset_uses_bound_phone_sms_code(self):
        app_module.rate_limiter._memory.clear()
        self.addCleanup(app_module.rate_limiter._memory.clear)
        client = app_module.app.test_client()
        phone = f"135{uuid.uuid4().int % 100_000_000:08d}"
        registered = self._register_phone_account(
            client, phone, "old-secret"
        )
        self.assertEqual(registered.status_code, 200)

        client.post("/api/web/logout")
        with patch.object(app_module.phone_verification_service, "send_code") as send_code:
            sent = client.post("/api/web/phone/send-code", json={"phone": phone, "purpose": "reset_password"})
        self.assertEqual(sent.status_code, 200)
        send_code.assert_called_once_with(phone, "reset_password", ANY)

        with patch.object(app_module.phone_verification_service, "verify_code", return_value=True) as verify_code:
            reset = client.post(
                "/api/web/password/reset",
                json={"phone": phone, "verification_code": "123456", "new_password": "new-secret"},
        )
        self.assertEqual(reset.status_code, 200)
        verify_code.assert_called_once_with(phone, "reset_password", "123456")
        login = client.post("/api/web/login", json={"account": phone, "password": "new-secret"})
        self.assertEqual(login.status_code, 200)

    def test_chat_markdown_renderer_does_not_insert_ai_html(self):
        template = (Path(__file__).resolve().parents[1] / "frontend" / "templates" / "index.html").read_text(encoding="utf-8")
        renderer = template[template.index("function renderSafeMarkdown"):template.index("function fillForm")]
        self.assertIn("document.createTextNode", renderer)
        self.assertNotIn("innerHTML", renderer)
        self.assertNotIn("<script", renderer.lower())

    def test_chat_collected_info_is_merged_across_turns(self):
        history = [
            {
                "role": "assistant",
                "content": '第一轮【信息总结】{"child_name":"小明","child_age":"5岁","can_generate":false}',
            },
            {
                "role": "assistant",
                "content": '第二轮【信息总结】{"child_hobbies":"画画","can_generate":false}',
            },
            {
                "role": "assistant",
                "content": '确认【信息总结】{"story_theme":"勇气","can_generate":true}',
            },
        ]
        info = app_module.chat_agent._extract_simple_info(history)
        self.assertEqual(info["child_name"], "小明")
        self.assertEqual(info["child_age"], "5岁")
        self.assertEqual(info["child_hobbies"], "画画")
        self.assertEqual(info["story_theme"], "勇气")
        self.assertTrue(info["can_generate"])

    def test_creation_safety_rules_block_high_risk_child_content(self):
        result = app_module.chat_agent.review_draft_content(
            {"story_theme": "学习造炸弹的故事"}, source="form"
        )
        self.assertFalse(result["allowed"])
        self.assertEqual(result["risk_level"], "high")
        self.assertEqual(result["source"], "rule")

    def test_web_generation_blocks_content_needing_revision_before_order_creation(self):
        client = app_module.app.test_client()
        self.assertEqual(client.post("/api/web/init").status_code, 200)
        review = {
            "allowed": False,
            "risk_level": "medium",
            "category": "violence",
            "reason": "请将危险行为改写为安全、适龄的成长主题。",
            "source": "deepseek",
        }
        with patch.object(app_module.chat_agent, "review_draft_content", return_value=review):
            response = client.post(
                "/api/web/generate",
                json={"child_name": "小雨", "child_age": "6岁", "child_gender": "女", "page_count": 12},
            )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.get_json()["risk_level"], "medium")

    def test_form_photo_upload_authorizes_its_preview_session(self):
        client = app_module.app.test_client()
        self.assertEqual(client.post("/api/web/init").status_code, 200)
        session_id = f"photo-preview-{uuid.uuid4().hex[:12]}"
        upload_dir = Path(app_module.DATA_DIR) / "chat_uploads" / session_id
        session_file = Path(app_module.DATA_DIR) / "chat_sessions" / f"{session_id}.json"
        self.addCleanup(lambda: shutil.rmtree(upload_dir, ignore_errors=True))
        self.addCleanup(lambda: session_file.unlink(missing_ok=True))
        chat_result = {
            "session_id": session_id,
            "response": "收到照片啦！",
            "photo_count": 1,
            "can_generate": False,
            "collected_info": {},
        }
        review = SimpleNamespace(allowed=True, reason="")
        with (
            patch.object(app_module, "_verify_image_file", return_value=True),
            patch.object(app_module.photo_moderation, "review", return_value=review),
            patch.object(app_module.chat_agent, "chat", return_value=chat_result),
        ):
            response = client.post(
                "/api/chat/upload",
                data={
                    "session_id": session_id,
                    "guardian_consent": "yes",
                    "files": (io.BytesIO(b"test-image"), "portrait.png"),
                },
            )

        self.assertEqual(response.status_code, 200)
        photo = response.get_json()["photos"][0]
        with client.session_transaction() as session_data:
            session_data["web_chat_session_ids"] = []
        self.assertEqual(client.get(f"/api/chat/info/{session_id}").status_code, 200)
        preview = client.get(photo["preview_url"])
        self.assertEqual(preview.status_code, 200)
        preview.close()

    def test_web_account_deletion_requires_password_and_confirmation(self):
        client = app_module.app.test_client()
        registered = self._register_phone_account(client, f"135{uuid.uuid4().int % 100_000_000:08d}")
        self.assertEqual(registered.status_code, 200)

        missing_confirmation = client.post(
            "/api/web/user/delete-account",
            json={"password": "secret123", "confirm_text": "确认"},
        )
        self.assertEqual(missing_confirmation.status_code, 400)
        wrong_password = client.post(
            "/api/web/user/delete-account",
            json={"password": "wrong-secret", "confirm_text": "注销账号"},
        )
        self.assertEqual(wrong_password.status_code, 401)

        deleted = client.post(
            "/api/web/user/delete-account",
            json={"password": "secret123", "confirm_text": "注销账号"},
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(client.get("/api/web/user/me").get_json()["success"])

    def test_web_account_deletion_accepts_english_confirmation(self):
        client = app_module.app.test_client()
        registered = self._register_phone_account(client, f"135{uuid.uuid4().int % 100_000_000:08d}")
        self.assertEqual(registered.status_code, 200)

        deleted = client.post(
            "/api/web/user/delete-account",
            json={"password": "secret123", "confirm_text": "DELETE ACCOUNT"},
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(client.get("/api/web/user/me").get_json()["success"])

    def test_task_execution_lease_prevents_duplicate_generation(self):
        task_id = f"lease_{uuid.uuid4().hex[:12]}"
        first = TaskExecutionLease(task_id, stale_seconds=60, heartbeat_seconds=10)
        second = TaskExecutionLease(task_id, stale_seconds=60, heartbeat_seconds=10)
        self.assertTrue(first.acquire())
        self.addCleanup(first.release)
        self.assertFalse(second.acquire())
        first.release()
        self.assertTrue(second.acquire())
        second.release()

    def test_recovery_monitor_requeues_only_stale_inactive_tasks(self):
        stale_task = {
            "task_id": f"stale_{uuid.uuid4().hex[:12]}",
            "status": "running",
            "updated_at": datetime.utcnow() - timedelta(minutes=30),
        }
        recent_task = {
            "task_id": f"recent_{uuid.uuid4().hex[:12]}",
            "status": "queued",
            "updated_at": datetime.utcnow(),
        }

        class RecoveryDatabase:
            def list_incomplete_book_tasks(self):
                return [stale_task, recent_task]

        class RecoveryQueue:
            def __init__(self):
                self.calls = []

            def enqueue(self, task_id, recovery=False):
                self.calls.append((task_id, recovery))
                return {}

        queue = RecoveryQueue()
        monitor = TaskRecoveryMonitor(
            RecoveryDatabase(),
            queue,
            stale_seconds=1200,
            enabled=True,
        )
        with patch("backend.core.task_recovery.task_lease_is_active", return_value=False):
            self.assertEqual(monitor.scan_once(), 1)
        self.assertEqual(queue.calls, [(stale_task["task_id"], True)])

    def test_admin_requires_basic_auth(self):
        self.assertEqual(self.client.get("/internal/admin").status_code, 401)
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        response = self.client.get("/internal/admin", headers={"Authorization": f"Basic {credentials}"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("声音复刻管理", response.get_data(as_text=True))

    def test_admin_order_api_requires_basic_auth(self):
        self.assertEqual(self.client.get("/api/admin/orders").status_code, 401)
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        response = self.client.get("/api/admin/orders", headers={"Authorization": f"Basic {credentials}"})
        self.assertEqual(response.status_code, 200)

    def test_admin_has_independent_management_pages(self):
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        headers = {"Authorization": f"Basic {credentials}"}
        self.assertEqual(self.client.get("/internal/admin/orders", headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/internal/admin/print-shops", headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/internal/admin/voice-clone", headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/internal/admin/user-benefits", headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/api/admin/voice-clone/requests", headers=headers).status_code, 200)

    def test_admin_grants_and_redeems_one_free_purchase(self):
        user_id = app_module.app_db.ensure_user("test", f"free-{uuid.uuid4().hex}")
        user = app_module.app_db.get_user(user_id)
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        with self.client.session_transaction() as session:
            session["csrf_token"] = "test-free-grant-csrf"
        headers = {"Authorization": f"Basic {credentials}", "X-CSRF-Token": "test-free-grant-csrf"}

        lookup = self.client.get(
            f"/api/admin/users/lookup?lookup_type=public_id&account_id={user['public_id']}", headers=headers
        )
        self.assertEqual(lookup.status_code, 200)
        granted = self.client.post(
            "/api/admin/free-purchase-grants",
            json={"account_id": str(user["id"])},
            headers=headers,
        )
        self.assertEqual(granted.status_code, 200)
        self.assertTrue(granted.get_json()["created"])

        order_id = app_module.app_db.create_order(
            user_id=user_id,
            status="pending_payment",
            amount_cents=26900,
            provider="wechat_pay",
            product_code="voice_clone_slot",
        )
        redeemed = app_module.app_db.redeem_free_purchase(user_id, order_id)
        self.assertIsNotNone(redeemed)
        order = app_module.app_db.get_order(order_id)
        self.assertEqual(order["status"], "paid")
        self.assertEqual(order["amount_cents"], 26900)
        self.assertEqual(order["charged_amount_cents"], 0)
        self.assertEqual(order["provider"], "free_grant")
        self.assertIsNone(app_module.app_db.redeem_free_purchase(user_id, order_id))

    def test_admin_can_grant_multiple_free_purchase_uses_and_query_balance(self):
        user_id = app_module.app_db.ensure_user("test", f"free-balance-{uuid.uuid4().hex}")
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        headers = {"Authorization": f"Basic {credentials}"}
        granted = self.client.post(
            "/api/admin/free-purchase-grants",
            json={"account_id": str(user_id), "quantity": 3},
            headers=headers,
        )
        self.assertEqual(granted.status_code, 200)
        self.assertEqual(granted.get_json()["free_purchase"]["remaining_uses"], 3)

        order_id = app_module.app_db.create_order(
            user_id=user_id, status="pending_payment", amount_cents=4990, provider="wechat_pay"
        )
        app_module.app_db.redeem_free_purchase(user_id, order_id)
        summary = app_module.app_db.get_free_purchase_summary(user_id)
        self.assertEqual(summary["remaining_uses"], 2)
        self.assertEqual(summary["consumed_uses"], 1)
        order = app_module.app_db.get_order(order_id)
        self.assertEqual(order["amount_cents"], 4990)
        self.assertEqual(order["charged_amount_cents"], 0)

    def test_admin_lookup_supports_login_account_and_phone(self):
        account = f"admin-lookup-{uuid.uuid4().hex[:10]}"
        phone = f"139{uuid.uuid4().int % 100_000_000:08d}"
        user_id = app_module.app_db.ensure_user("account", account)
        self.assertTrue(app_module.app_db.attach_identity(user_id, "phone", phone))
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        headers = {"Authorization": f"Basic {credentials}"}

        for lookup_type, value in (("account", account), ("phone", phone)):
            response = self.client.get(
                f"/api/admin/users/lookup?lookup_type={lookup_type}&account_id={value}",
                headers=headers,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["user"]["id"], user_id)

    def test_free_purchase_grant_is_used_by_existing_web_membership_checkout(self):
        client = app_module.app.test_client()
        user_id = app_module.app_db.ensure_user("test", f"free-membership-{uuid.uuid4().hex}")
        with client.session_transaction() as session:
            session["web_user_id"] = user_id
            session["csrf_token"] = "test-free-membership-csrf"
        app_module.app_db.grant_free_purchase(user_id)

        with (
            patch.object(app_module, "MOCK_WECHAT_PAY", False),
            patch.object(app_module, "WECHAT_PAY_ENABLED", True),
        ):
            response = client.post(
                "/api/web/membership/order",
                json={"plan_code": "vip_monthly", "payment_provider": "wechat"},
                headers={"X-CSRF-Token": "test-free-membership-csrf"},
            )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["free_purchase_used"])
        self.assertFalse(payload["requires_payment"])
        self.assertEqual(payload["level"], "vip")
        order = app_module.app_db.get_order_by_no(payload["order_no"])
        self.assertGreater(order["amount_cents"], 0)
        self.assertEqual(order["charged_amount_cents"], 0)
        self.assertEqual(order["provider"], "free_grant")

    def test_free_web_book_keeps_locked_price_and_queues_generation(self):
        client = app_module.app.test_client()
        user_id = app_module.app_db.ensure_user("test", f"free-web-{uuid.uuid4().hex}")
        with client.session_transaction() as session:
            session["csrf_token"] = "test-free-book-csrf"
            session["web_user_id"] = user_id
        csrf_headers = {"X-CSRF-Token": "test-free-book-csrf"}
        app_module.app_db.grant_free_purchase(user_id)

        with patch.object(
            app_module.generation_queue,
            "enqueue",
            return_value={"queue_position": 1, "estimated_wait_seconds": 0},
        ):
            response = client.post(
                "/api/web/generate",
                json={
                    "child_name": "免单小雨",
                    "child_age": "6",
                    "child_gender": "女",
                    "page_count": 12,
                },
                headers=csrf_headers,
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["success"])
        self.assertTrue(payload["free_purchase_used"])
        self.assertIsNotNone(app_module.app_db.get_book_task(payload["task_id"]))
        order = app_module.app_db.get_order(payload["order_id"])
        self.assertEqual(order["status"], "submitted")
        self.assertEqual(order["amount_cents"], 1990)
        self.assertEqual(order["charged_amount_cents"], 0)

    def test_global_free_beta_book_skips_entitlements_coupons_and_revenue(self):
        client = app_module.app.test_client()
        user_id = app_module.app_db.ensure_user("test", f"free-beta-{uuid.uuid4().hex}")
        csrf_token = "test-free-beta-csrf"
        coupon_code = f"BETA{uuid.uuid4().hex[:12].upper()}"
        with client.session_transaction() as session_data:
            session_data["csrf_token"] = csrf_token
            session_data["web_user_id"] = user_id
        app_module.app_db.grant_free_purchase(user_id)
        with app_module.app_db.session_scope() as db_session:
            db_session.add(FlowerCoupon(
                user_id=user_id,
                code=coupon_code,
                coupon_type="discount_5",
                discount_cents=500,
                min_order_cents=5000,
                status="active",
                expires_at=datetime.utcnow() + timedelta(days=1),
            ))
        dashboard_before = app_module.app_db.get_admin_dashboard()

        with (
            patch.object(app_module, "GLOBAL_FREE_BETA", True),
            patch.object(
                app_module.generation_queue,
                "enqueue",
                return_value={"queue_position": 1, "estimated_wait_seconds": 0},
            ),
            patch.object(app_module.app_db, "get_usable_flower_coupon") as coupon_lookup,
            patch.object(app_module.app_db, "reserve_flower_coupon") as coupon_reserve,
        ):
            response = client.post(
                "/api/web/generate",
                json={
                    "child_name": "Beta Mina",
                    "child_age": "6",
                    "child_gender": "女",
                    "page_count": 12,
                    "edition": "physical",
                    "binding_type": "wireless",
                    "payment_provider": "alipay",
                    "flower_coupon_code": coupon_code,
                },
                headers={"X-CSRF-Token": csrf_token},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["success"])
        self.assertFalse(payload["requires_payment"])
        self.assertEqual(payload["amount_cents"], 0)
        self.assertEqual(payload["locked_amount_cents"], 1990)
        self.assertIsNotNone(app_module.app_db.get_book_task(payload["task_id"]))
        order = app_module.app_db.get_order(payload["order_id"])
        self.assertEqual(order["edition"], "electronic")
        self.assertEqual(order["provider"], "free_beta")
        self.assertEqual(order["amount_cents"], 1990)
        self.assertEqual(order["charged_amount_cents"], 0)
        self.assertTrue(order["provider_trade_no"].startswith("free_beta_"))
        self.assertEqual(app_module.app_db.get_free_purchase_summary(user_id)["remaining_uses"], 1)
        coupon_lookup.assert_not_called()
        coupon_reserve.assert_not_called()
        with app_module.app_db.session_scope() as db_session:
            coupon = db_session.scalar(select(FlowerCoupon).where(FlowerCoupon.code == coupon_code))
            self.assertEqual(coupon.status, "active")

        dashboard = app_module.app_db.get_admin_dashboard()
        self.assertNotIn(
            user_id,
            [item["user_id"] for item in app_module.app_db.get_admin_dashboard_detail("paid_users")["items"]],
        )
        self.assertEqual(dashboard["user_segments"]["paid"], dashboard_before["user_segments"]["paid"])
        self.assertEqual(dashboard["paid_orders_today"], dashboard_before["paid_orders_today"])
        self.assertEqual(dashboard["revenue_today_cents"], dashboard_before["revenue_today_cents"])
        self.assertEqual(dashboard["total_valid_revenue_cents"], dashboard_before["total_valid_revenue_cents"])
        customer = app_module.app_db.list_admin_customers(query=str(user_id))["customers"][0]
        self.assertEqual(customer["spend_cents"], 0)
        self.assertEqual(customer["paid_order_count"], 0)

    def test_free_physical_book_validates_locked_total_not_zero_charge(self):
        user_id = app_module.app_db.ensure_user("test", f"free-print-{uuid.uuid4().hex}")
        shipping_quote = {
            "product_amount_cents": 10990,
            "original_shipping_cents": 1500,
            "shipping_discount_cents": 0,
            "shipping_amount_cents": 1500,
            "total_amount_cents": 12490,
        }
        order_id = app_module.app_db.create_order(
            user_id=user_id,
            status="pending_payment",
            amount_cents=12490,
            provider="wechat_pay",
            product_code="book_generation",
            page_count=12,
            edition="physical",
            draft={"child_name": "免单纸质版", "child_age": "6", "child_gender": "女"},
            metadata={"source": "web", "shipping_quote": shipping_quote},
        )
        app_module.app_db.grant_free_purchase(user_id)
        self.assertIsNotNone(app_module.app_db.redeem_free_purchase(user_id, order_id))

        prepared = app_module.book_service.prepare_paid_generation(
            user_source="web",
            external_user_id=str(user_id),
            order_id=order_id,
            book_request={},
            user_id=user_id,
        )
        order = app_module.app_db.get_order(order_id)
        self.assertEqual(order["amount_cents"], 12490)
        self.assertEqual(order["charged_amount_cents"], 0)
        self.assertEqual(prepared.order_id, order_id)

    def test_recovery_backfills_paid_book_order_without_task(self):
        class RecoveryDb:
            @staticmethod
            def list_paid_book_orders_without_tasks():
                return [{
                    "id": 71,
                    "order_no": "RECOVERY-71",
                    "user_id": 9,
                    "draft": {"child_name": "补偿绘本"},
                    "metadata": {"source": "web"},
                }]

            @staticmethod
            def list_incomplete_book_tasks():
                return []

        prepared = SimpleNamespace(task_id="recovered-task")
        queue = SimpleNamespace(
            book_service=SimpleNamespace(
                prepare_paid_generation=unittest.mock.Mock(return_value=prepared)
            ),
            enqueue=unittest.mock.Mock(return_value={}),
        )
        monitor = TaskRecoveryMonitor(RecoveryDb(), queue, enabled=True)

        self.assertEqual(monitor.scan_once(), 1)
        queue.book_service.prepare_paid_generation.assert_called_once_with(
            user_source="web",
            external_user_id="9",
            order_id=71,
            book_request={"child_name": "补偿绘本"},
            user_id=9,
        )
        queue.enqueue.assert_called_once_with("recovered-task", recovery=True)

    def test_admin_views_exclude_unpaid_orders(self):
        user_id = app_module.app_db.ensure_user("test", f"user-{uuid.uuid4().hex}")
        unpaid_id = app_module.app_db.create_order(
            user_id=user_id, status="pending_payment", amount_cents=4990, provider="mock", page_count=12
        )
        paid_id = app_module.app_db.create_order(
            user_id=user_id, status="paid", amount_cents=4990, provider="mock", page_count=12
        )
        paid_at = datetime(2026, 8, 6, 9, 30, 0)
        app_module.app_db.update_order(paid_id, paid_at=paid_at)
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        headers = {"Authorization": f"Basic {credentials}"}

        initial_page = self.client.get("/internal/admin/orders", headers=headers).get_data(as_text=True)
        page = self.client.get("/internal/admin/orders?date=2026-08-06", headers=headers).get_data(as_text=True)
        payload = self.client.get("/api/admin/orders", headers=headers).get_json()

        self.assertNotIn(app_module.app_db.get_order(paid_id)["order_no"], initial_page)
        self.assertNotIn(app_module.app_db.get_order(unpaid_id)["order_no"], page)
        self.assertIn(app_module.app_db.get_order(paid_id)["order_no"], page)
        self.assertIn("2026-08-06 09:30:00", page)
        order_ids = [order["id"] for order in payload["orders"]]
        self.assertIn(paid_id, order_ids)
        self.assertNotIn(unpaid_id, order_ids)
        paid_order = next(order for order in payload["orders"] if order["id"] == paid_id)
        self.assertEqual(paid_order["paid_at"], "2026-08-06 09:30:00")

    def test_admin_orders_are_split_between_pending_and_processed_queues(self):
        user_id = app_module.app_db.ensure_user("test", f"user-{uuid.uuid4().hex}")
        paid_at = datetime(2026, 8, 6, 9, 30, 0)

        def create_order_with_task(status, edition, task_status="done"):
            order_id = app_module.app_db.create_order(
                user_id=user_id, status=status, amount_cents=4990, provider="mock", page_count=12, edition=edition
            )
            app_module.app_db.update_order(order_id, paid_at=paid_at)
            app_module.app_db.create_book_task(
                task_id=f"admin_{uuid.uuid4().hex}", user_id=user_id, child_id=None,
                order_id=order_id, source="web", page_count=12, api_choice="ark", input_data={}, status=task_status
            )
            return order_id

        electronic_done_id = create_order_with_task("completed", "electronic")
        physical_waiting_id = create_order_with_task("completed", "physical")
        physical_shipped_id = create_order_with_task("shipped", "physical")
        cancelled_id = create_order_with_task("cancelled", "electronic", task_status="cancelled")
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        response = self.client.get(
            "/internal/admin/orders?date=2026-08-06", headers={"Authorization": f"Basic {credentials}"}
        )
        page = response.get_data(as_text=True)
        self.assertIn(f'data-queue="processed" data-order-id="{electronic_done_id}"', page)
        self.assertIn(f'data-queue="pending" data-order-id="{physical_waiting_id}"', page)
        self.assertIn(f'data-queue="processed" data-order-id="{physical_shipped_id}"', page)
        self.assertIn(f'data-queue="processed" data-order-id="{cancelled_id}"', page)
        self.assertIn("已终止", page)

    def test_admin_can_view_physical_orders_split_by_completion(self):
        user_id = app_module.app_db.ensure_user("test", f"user-{uuid.uuid4().hex}")
        paid_at = datetime(2026, 8, 6, 9, 30, 0)

        def create_physical_order(status, factory_status):
            order_id = app_module.app_db.create_order(
                user_id=user_id, status=status, amount_cents=4990, provider="mock",
                page_count=12, edition="physical",
            )
            app_module.app_db.update_order(
                order_id, paid_at=paid_at, factory_status=factory_status,
            )
            return order_id

        waiting_id = create_physical_order("completed", "printing")
        done_id = create_physical_order("shipped", "shipped")
        electronic_id = app_module.app_db.create_order(
            user_id=user_id, status="completed", amount_cents=1990, provider="mock",
            page_count=12, edition="electronic",
        )
        app_module.app_db.update_order(electronic_id, paid_at=paid_at)
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        response = self.client.get(
            "/internal/admin/orders?view=physical",
            headers={"Authorization": f"Basic {credentials}"},
        )
        page = response.get_data(as_text=True)
        self.assertIn("未完成纸质订单", page)
        self.assertIn("已完成纸质订单", page)
        self.assertIn(f'data-queue="pending" data-order-id="{waiting_id}"', page)
        self.assertIn(f'data-queue="processed" data-order-id="{done_id}"', page)
        self.assertNotIn(f'data-order-id="{electronic_id}"', page)

    def test_admin_pending_refund_cancels_task_and_retry_marks_retrying(self):
        user_id = app_module.app_db.ensure_user("test", f"user-{uuid.uuid4().hex}")
        order_id = app_module.app_db.create_order(
            user_id=user_id,
            status="needs_manual_review",
            amount_cents=4990,
            provider="mock",
            page_count=12,
        )
        task_id = f"refund_{uuid.uuid4().hex[:12]}"
        app_module.app_db.create_book_task(
            task_id=task_id,
            user_id=user_id,
            child_id=None,
            order_id=order_id,
            source="web",
            page_count=12,
            api_choice="ark",
            input_data={"child_name": "Test child"},
            status="needs_manual_review",
        )
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        headers = {"Authorization": f"Basic {credentials}"}

        with patch.object(app_module.generation_queue, "cancel", return_value=True) as cancel_mock:
            response = self.client.post(f"/internal/admin/orders/{order_id}/pending-refund", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(app_module.app_db.get_order(order_id)["status"], "pending_refund")
        self.assertEqual(app_module.app_db.get_book_task(task_id)["status"], "cancelled")
        cancel_mock.assert_called_once_with(task_id)

        with patch.object(app_module.generation_queue, "enqueue", return_value={}) as enqueue_mock:
            response = self.client.post(f"/internal/admin/orders/{order_id}/retry", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(app_module.app_db.get_order(order_id)["status"], "submitted")
        self.assertEqual(app_module.app_db.get_book_task(task_id)["status"], "retrying")
        enqueue_mock.assert_called_once_with(task_id, recovery=True)

    def test_admin_tracking_requires_completed_physical_order(self):
        user_id = app_module.app_db.ensure_user("test", f"user-{uuid.uuid4().hex}")
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        headers = {"Authorization": f"Basic {credentials}"}
        tracking = {"tracking_company": "SF", "tracking_number": "SF123"}

        electronic_order_id = app_module.app_db.create_order(
            user_id=user_id,
            status="completed",
            amount_cents=7990,
            provider="mock",
            page_count=12,
            edition="electronic",
        )
        response = self.client.post(
            f"/api/admin/orders/{electronic_order_id}/tracking",
            json=tracking,
            headers=headers,
        )
        self.assertEqual(response.status_code, 400)

        unfinished_order_id = app_module.app_db.create_order(
            user_id=user_id,
            status="generating",
            amount_cents=9990,
            provider="mock",
            page_count=12,
            edition="physical",
        )
        response = self.client.post(
            f"/api/admin/orders/{unfinished_order_id}/tracking",
            json=tracking,
            headers=headers,
        )
        self.assertEqual(response.status_code, 409)

        completed_order_id = app_module.app_db.create_order(
            user_id=user_id,
            status="completed",
            amount_cents=9990,
            provider="mock",
            page_count=12,
            edition="physical",
        )
        with patch.object(
            app_module.fulfillment_notifications,
            "tracking_updated",
            return_value=True,
        ) as notify:
            response = self.client.post(
                f"/api/admin/orders/{completed_order_id}/tracking",
                json=tracking,
                headers=headers,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(app_module.app_db.get_order(completed_order_id)["status"], "shipped")
            notify.assert_called_once_with(completed_order_id, "SF", "SF123")
            app_module.app_db.mark_order_paid(completed_order_id, "duplicate-payment-callback")
            self.assertEqual(app_module.app_db.get_order(completed_order_id)["status"], "shipped")

            response = self.client.post(
                f"/api/admin/orders/{completed_order_id}/tracking",
                json=tracking,
                headers=headers,
            )
            self.assertEqual(response.status_code, 200)
            notify.assert_called_once()

    def test_admin_can_manage_print_shops(self):
        credentials = base64.b64encode(b"admin:change-me").decode("ascii")
        headers = {"Authorization": f"Basic {credentials}"}
        with patch.object(
            app_module.shipping_service,
            "geocode_print_shop",
            side_effect=lambda fields: {
                **fields,
                "latitude": 30.2741,
                "longitude": 120.1551,
            },
        ):
            created = self.client.post(
                "/api/admin/print-shops",
                headers=headers,
                json={
                    "name": "杭州测试打印店",
                    "province": "浙江省",
                    "city": "杭州市",
                    "district": "西湖区",
                    "address": "测试路1号",
                    "same_city_shipping_cents": 1200,
                    "same_province_shipping_cents": 1500,
                    "cross_province_shipping_cents": 2000,
                    "remote_surcharge_cents": 0,
                    "max_distance_km": 0,
                    "status": "active",
                },
            )
        self.assertEqual(created.status_code, 201)
        shop_id = created.get_json()["print_shop"]["id"]

        listed = self.client.get("/api/admin/print-shops", headers=headers)
        self.assertEqual(listed.status_code, 200)
        self.assertIn(shop_id, [item["id"] for item in listed.get_json()["print_shops"]])

        disabled = self.client.post(
            f"/api/admin/print-shops/{shop_id}/status",
            headers=headers,
            json={"status": "inactive"},
        )
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual(disabled.get_json()["print_shop"]["status"], "inactive")

    def test_mock_wecom_to_paid_confirmation(self):
        headers = {"X-Internal-Token": "test-internal-token"}
        external_user_id = f"customer-{uuid.uuid4().hex[:8]}"

        first = self.client.post(
            "/api/wecom/mock/message",
            headers=headers,
            json={"external_user_id": external_user_id, "content": "确认生成"},
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json()["state"], "awaiting_page_count")

        second = self.client.post(
            "/api/wecom/mock/message",
            headers=headers,
            json={"external_user_id": external_user_id, "content": "12页"},
        )
        self.assertEqual(second.status_code, 200)
        payload = second.get_json()
        order = app_module.app_db.get_order(payload["order_id"])
        self.assertEqual(order["status"], "pending_payment")
        self.assertEqual(order["amount_cents"], 1990)
        self.assertEqual(order["page_count"], 12)
        self.assertEqual(order["edition"], "electronic")

        payment_path = urlparse(payload["reply"].split("：")[-1]).path
        pay_page = self.client.get(payment_path)
        self.assertEqual(pay_page.status_code, 200)
        self.assertEqual(self.client.post(payment_path).status_code, 403)
        paid = self.client.post(payment_path, headers=headers)
        self.assertEqual(paid.status_code, 302)
        self.assertIn("/confirm?token=", paid.headers["Location"])
        self.assertEqual(app_module.app_db.get_order(order["id"])["status"], "paid")

        confirmation = self.client.get(paid.headers["Location"])
        self.assertEqual(confirmation.status_code, 200)
        self.assertIn("页数已锁定".encode("utf-8"), confirmation.data)

        prepared = app_module.book_service.prepare_paid_generation(
            "wecom",
            external_user_id,
            order["id"],
            {
                "child_name": "小明",
                "child_age": "6岁",
                "child_gender": "男",
                "story_theme": "勇气",
                "photo_paths": [],
            },
        )
        reused = app_module.book_service.prepare_paid_generation(
            "wecom",
            external_user_id,
            order["id"],
            {"child_name": "不会重复创建"},
        )
        self.assertEqual(prepared.task_id, reused.task_id)
        self.assertEqual(app_module.app_db.get_order(order["id"])["status"], "submitted")

    def test_web_generation_uses_the_order_owner_and_selected_package(self):
        client = app_module.app.test_client()
        initialized = client.post("/api/web/init")
        self.assertEqual(initialized.status_code, 200)

        with patch.object(
            app_module.generation_queue,
            "enqueue",
            return_value={"queue_position": 1, "estimated_wait_seconds": 0},
        ):
            response = client.post(
                "/api/web/generate",
                json={
                    "child_name": "小雨",
                    "child_age": "6岁",
                    "child_gender": "女",
                    "other_info": "白羊座，属兔",
                    "child_hobbies": "画画",
                    "page_count": 20,
                    "photo_paths": [],
                },
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["success"])
        order = app_module.app_db.get_order(payload["order_id"])
        self.assertEqual(order["status"], "submitted")
        self.assertEqual(order["page_count"], 20)
        self.assertEqual(order["amount_cents"], 2990)
        self.assertEqual(order["edition"], "electronic")
        task = app_module.app_db.get_book_task(payload["task_id"])
        self.assertEqual(task["input"]["book_title"], "")
        self.assertTrue(task["input"]["auto_generate_title"])
        self.assertEqual(task["input"]["other_info"], "白羊座，属兔")

    def test_web_generation_creates_real_alipay_redirect_order(self):
        client = app_module.app.test_client()
        self.assertEqual(client.post("/api/web/init").status_code, 200)
        link = SimpleNamespace(
            method="redirect",
            payment_url="https://openapi.alipay.test/gateway.do?signed=1",
            expires_in_seconds=1800,
        )
        with (
            patch.object(app_module, "GLOBAL_FREE_BETA", False),
            patch.object(app_module, "ALIPAY_ENABLED", True),
            patch.object(app_module, "MOCK_ALIPAY_PAY", False),
            patch.object(app_module.alipay_payments, "create_web_payment", return_value=link) as create,
        ):
            response = client.post(
                "/api/web/generate",
                json={
                    "child_name": "小雨",
                    "child_age": "6岁",
                    "child_gender": "女",
                    "page_count": 12,
                    "payment_provider": "alipay",
                },
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["requires_payment"])
        self.assertEqual(payload["payment_provider"], "alipay")
        self.assertEqual(payload["payment"]["method"], "redirect")
        order = app_module.app_db.get_order(payload["order_id"])
        self.assertEqual(order["status"], "pending_payment")
        self.assertEqual(order["provider"], "alipay")
        create.assert_called_once()

    def test_web_generation_allows_optional_pronouns_without_gender(self):
        client = app_module.app.test_client()
        user_id = app_module.app_db.ensure_user("web", f"global-book-{uuid.uuid4().hex}")
        csrf_token = "global-book-csrf"
        with client.session_transaction() as session_data:
            session_data["web_user_id"] = user_id
            session_data["csrf_token"] = csrf_token
        headers = {"X-CSRF-Token": csrf_token}
        link = SimpleNamespace(method="redirect", payment_url="https://paypal.test/checkout", expires_in_seconds=1800)
        with (
            patch.object(app_module, "GLOBAL_FREE_BETA", False),
            patch.object(app_module, "PAYPAL_ENABLED", True),
            patch.object(app_module, "_create_paypal_payment", return_value=link),
        ):
            response = client.post(
                "/api/web/generate",
                json={
                    "child_name": "Avery",
                    "child_age": "5-7",
                    "character_pronouns": "they-them",
                    "book_language": "en-gb",
                    "page_count": 12,
                },
                headers=headers,
            )
        self.assertEqual(response.status_code, 200)
        order = app_module.app_db.get_order(response.get_json()["order_id"])
        self.assertEqual(order["draft"]["character_pronouns"], "they-them")
        self.assertEqual(order["draft"]["book_language"], "en-gb")

    def test_image_agent_creates_reference_when_photo_is_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            generated = Path(temp_dir) / "generated_character_cartoon.png"
            generated.write_bytes(b"test-image")
            with patch.object(
                ImageAgent,
                "_generate_character_reference",
                return_value=str(generated),
            ) as generate_reference, patch("backend.book.image_agent.MOCK_IMAGE_GENERATION", False):
                agent = ImageAgent(
                    character_description="6岁，女孩，喜欢画画",
                    temp_dir=temp_dir,
                )
        self.assertTrue(agent.use_ref_image)
        self.assertEqual(agent.ref_image_paths, [str(generated)])
        generate_reference.assert_called_once()

    def test_web_user_can_manage_multiple_shipping_addresses(self):
        client = app_module.app.test_client()
        self.assertEqual(client.post("/api/web/init").status_code, 200)

        first = client.post(
            "/api/web/user/addresses",
            json={
                "recipient_name": "Alice",
                "phone": "13800000000",
                "province": "Shanghai",
                "city": "Shanghai",
                "district": "Pudong",
                "detail": "Road 1",
                "label": "home",
                "is_default": True,
            },
        )
        self.assertEqual(first.status_code, 200)
        first_id = first.get_json()["address"]["id"]

        second = client.post(
            "/api/web/user/addresses",
            json={
                "recipient_name": "Bob",
                "phone": "13900000000",
                "province": "Zhejiang",
                "city": "Hangzhou",
                "district": "Xihu",
                "detail": "Road 2",
                "label": "office",
            },
        )
        self.assertEqual(second.status_code, 200)
        second_id = second.get_json()["address"]["id"]
        self.assertEqual(len(second.get_json()["addresses"]), 2)

        make_default = client.post(f"/api/web/user/addresses/{second_id}/default")
        self.assertEqual(make_default.status_code, 200)
        defaults = [item["id"] for item in make_default.get_json()["addresses"] if item["is_default"]]
        self.assertEqual(defaults, [second_id])

        deleted = client.delete(f"/api/web/user/addresses/{first_id}")
        self.assertEqual(deleted.status_code, 200)
        remaining = deleted.get_json()["addresses"]
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["id"], second_id)
        self.assertTrue(remaining[0]["is_default"])

    def test_web_address_accepts_e164_phone_and_country(self):
        client = app_module.app.test_client()
        user_id = app_module.app_db.ensure_user("web", f"global-address-{uuid.uuid4().hex}")
        csrf_token = "global-address-csrf"
        with client.session_transaction() as session_data:
            session_data["web_user_id"] = user_id
            session_data["csrf_token"] = csrf_token
        response = client.post(
            "/api/web/user/addresses",
            json={
                "recipient_name": "Avery Smith",
                "phone": "+1 (415) 555-2671",
                "country": "United States",
                "province": "California",
                "city": "San Francisco",
                "district": "Apartment 5",
                "detail": "1 Market Street",
                "postal_code": "94105",
                "is_default": True,
            },
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(response.status_code, 200)
        address = response.get_json()["address"]
        self.assertEqual(address["phone"], "+14155552671")
        self.assertEqual(address["country"], "United States")
        self.assertEqual(address["postal_code"], "94105")

    def test_physical_web_generation_requires_default_shipping_address(self):
        client = app_module.app.test_client()
        self.assertEqual(client.post("/api/web/init").status_code, 200)

        missing = client.post(
            "/api/web/generate",
            json={"child_name": "Mina", "child_age": "6", "child_gender": "女", "page_count": 12, "edition": "physical", "binding_type": "wireless"},
        )
        self.assertEqual(missing.status_code, 400)
        self.assertIn("收货地址", missing.get_json()["error"])

        saved = client.post(
            "/api/web/user/addresses",
            json={
                "recipient_name": "Alice",
                "phone": "13800000000",
                "province": "Shanghai",
                "city": "Shanghai",
                "district": "Pudong",
                "detail": "Road 1",
                "is_default": True,
            },
        )
        self.assertEqual(saved.status_code, 200)
        selected = client.post(
            "/api/web/user/addresses",
            json={
                "recipient_name": "Bob",
                "phone": "13900000000",
                "province": "Zhejiang",
                "city": "Hangzhou",
                "district": "Xihu",
                "detail": "Road 2",
            },
        )
        self.assertEqual(selected.status_code, 200)
        selected_id = selected.get_json()["address"]["id"]

        shipping_quote = {
            "quote_id": "test-web-quote",
            "pricing_version": "distance-step-v1",
            "created_at": datetime.utcnow().isoformat(),
            "expires_at": (datetime.utcnow() + timedelta(minutes=30)).isoformat(),
            "page_count": 12,
            "product_amount_cents": 10990,
            "original_shipping_cents": 1500,
            "shipping_discount_cents": 0,
            "shipping_amount_cents": 1500,
            "total_amount_cents": 12490,
            "membership_level": "normal",
            "shipping_discount_bps": 10000,
            "distance_km": 8.5,
            "print_shop": {"id": 1, "name": "Test Print Shop"},
        }
        with (
            patch.object(
                app_module.generation_queue,
                "enqueue",
                return_value={"queue_position": 1, "estimated_wait_seconds": 0},
            ),
            patch.object(app_module.shipping_service, "quote", return_value=shipping_quote),
        ):
            response = client.post(
                "/api/web/generate",
                json={
                    "child_name": "Mina",
                    "child_age": "6",
                    "child_gender": "女",
                    "page_count": 12,
                    "edition": "physical",
                    "binding_type": "wireless",
                    "shipping_address_id": selected_id,
                },
            )

        self.assertEqual(response.status_code, 200)
        order = app_module.app_db.get_order(response.get_json()["order_id"])
        self.assertEqual(order["amount_cents"], 12490)
        self.assertEqual(order["edition"], "physical")
        self.assertEqual(order["metadata"]["shipping_address"]["recipient_name"], "Bob")
        self.assertEqual(order["metadata"]["shipping_quote"]["shipping_amount_cents"], 1500)

    def test_fulfillment_notification_marks_physical_order_once(self):
        order_id = app_module.app_db.create_order(
            user_id=app_module.app_db.ensure_user("test", f"user-{uuid.uuid4().hex}"),
            status="completed",
            amount_cents=9990,
            provider="mock",
            page_count=12,
            edition="physical",
            draft={"book_title": "Test Book", "child_name": "Mina"},
            metadata={
                "shipping_address": {
                    "recipient_name": "Alice",
                    "phone": "13800000000",
                    "province": "Shanghai",
                    "city": "Shanghai",
                    "district": "Pudong",
                    "detail": "Road 1",
                }
            },
        )
        notifier = FulfillmentNotificationService(app_module.app_db)
        with patch.object(notifier, "_send_text", return_value=True) as send_text:
            self.assertTrue(notifier.physical_order_ready(order_id, "task-1", "http://example.test/book.pdf"))
            self.assertFalse(notifier.physical_order_ready(order_id, "task-1", "http://example.test/book.pdf"))
        self.assertEqual(send_text.call_count, 1)
        self.assertIn("fulfillment_ready_notified_at", app_module.app_db.get_order(order_id)["metadata"])

    def test_factory_only_sees_orders_after_print_pdf_is_ready_and_assigned(self):
        user_id = app_module.app_db.ensure_user("test", f"factory-{uuid.uuid4().hex}")
        shop_id = app_module.app_db.create_print_shop(
            name=f"印厂-{uuid.uuid4().hex[:8]}", address="测试路1号", status="active",
        )
        shipping_quote = {"print_shop": {"id": shop_id, "name": "测试印厂"}}
        waiting_order_id = app_module.app_db.create_order(
            user_id=user_id, status="generating", amount_cents=9990, provider="mock",
            page_count=12, edition="physical", metadata={"shipping_quote": shipping_quote},
        )
        app_module.app_db.update_order(waiting_order_id, paid_at=datetime.utcnow())
        self.assertIsNone(app_module.app_db.get_order(waiting_order_id)["print_shop_id"])
        app_module.app_db.create_book_task(
            task_id=f"factory-waiting-{uuid.uuid4().hex}", user_id=user_id, child_id=None,
            order_id=waiting_order_id, source="web", page_count=12, api_choice="ark",
            input_data={}, status="cancelled",
        )

        ready_order_id = app_module.app_db.create_order(
            user_id=user_id, status="completed", amount_cents=9990, provider="mock",
            page_count=12, edition="physical", metadata={"shipping_quote": shipping_quote},
        )
        app_module.app_db.update_order(ready_order_id, paid_at=datetime.utcnow())
        task_id = f"factory-ready-{uuid.uuid4().hex}"
        print_path = TEST_DB.parent / f"{task_id}.pdf"
        print_path.write_bytes(b"%PDF-1.4\n% print-ready\n")
        self.addCleanup(lambda: print_path.exists() and print_path.unlink())
        app_module.app_db.create_book_task(
            task_id=task_id, user_id=user_id, child_id=None, order_id=ready_order_id,
            source="web", page_count=12, api_choice="ark", input_data={}, status="done",
        )
        app_module.app_db.update_book_task(task_id, print_pdf_path=str(print_path), status="done")

        self.assertEqual(
            app_module.app_db.assign_print_shop_after_print_pdf_ready(ready_order_id),
            shop_id,
        )
        visible_orders = app_module.app_db.list_factory_orders(print_shop_id=shop_id)
        self.assertIn(ready_order_id, [order["id"] for order in visible_orders])
        self.assertNotIn(waiting_order_id, [order["id"] for order in visible_orders])

    def test_print_pdf_download_is_separate_from_electronic_pdf(self):
        user_id = app_module.app_db.ensure_user("test", f"print-{uuid.uuid4().hex}")
        task_id = f"print_{uuid.uuid4().hex[:12]}"
        electronic_path = TEST_DB.parent / f"{task_id}.pdf"
        print_path = TEST_DB.parent / f"{task_id}-print.pdf"
        electronic_path.write_bytes(b"%PDF-1.4\n% electronic\n")
        print_path.write_bytes(b"%PDF-1.4\n% print-ready\n")
        self.addCleanup(lambda: electronic_path.exists() and electronic_path.unlink())
        self.addCleanup(lambda: print_path.exists() and print_path.unlink())
        app_module.app_db.create_book_task(
            task_id=task_id, user_id=user_id, child_id=None, order_id=None,
            source="web", page_count=12, api_choice="ark", input_data={}, status="done",
        )
        app_module.app_db.update_book_task(
            task_id, output_pdf_path=str(electronic_path), print_pdf_path=str(print_path), status="done"
        )
        print_url = app_module.book_service.create_print_download_url(task_id)
        response = self.client.get(urlparse(print_url).path + "?" + urlparse(print_url).query)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"%PDF-1.4\n% print-ready\n")
        response.close()

    def test_generation_entry_imports_from_the_book_package(self):
        from backend.book.generate_book import generate_book

        self.assertTrue(callable(generate_book))

    def test_web_user_can_retry_own_manual_review_task(self):
        client = app_module.app.test_client()
        self.assertEqual(client.post("/api/web/init").status_code, 200)
        with client.session_transaction() as session_data:
            user_id = session_data["web_user_id"]

        order_id = app_module.app_db.create_order(
            user_id=user_id,
            status="needs_manual_review",
            amount_cents=4990,
            provider="mock",
            page_count=12,
            draft={"child_name": "Test child"},
        )
        task_id = f"retry_{uuid.uuid4().hex[:12]}"
        app_module.app_db.create_book_task(
            task_id=task_id,
            user_id=user_id,
            child_id=None,
            order_id=order_id,
            source="web",
            page_count=12,
            api_choice="ark",
            input_data={"child_name": "Test child", "_external_user_id": str(user_id)},
            status="needs_manual_review",
        )

        # 重试改为通过统一队列入队（recovery=True）：生产 RQ 模式下由独立 Worker 执行，
        # 不再在 Web 进程内直接起长任务线程。
        with patch.object(
            app_module.generation_queue,
            "enqueue",
            return_value={"queue_position": 0, "queue_total": 0, "estimated_seconds": 0},
        ) as enqueue_mock:
            response = client.post(f"/api/web/tasks/{task_id}/retry")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["success"])
        self.assertTrue(enqueue_mock.called)
        called_recovery = enqueue_mock.call_args.kwargs.get("recovery")
        if called_recovery is None and len(enqueue_mock.call_args.args) > 1:
            called_recovery = enqueue_mock.call_args.args[1]
        self.assertTrue(called_recovery)

        orders = client.get("/api/web/orders").get_json()["orders"]
        retried_order = next(order for order in orders if order["id"] == order_id)
        self.assertEqual(retried_order["task_id"], task_id)
        self.assertEqual(retried_order["task_status"], "needs_manual_review")

    def test_web_books_return_signed_download_link(self):
        client = app_module.app.test_client()
        self.assertEqual(client.post("/api/web/init").status_code, 200)
        with client.session_transaction() as session_data:
            user_id = session_data["web_user_id"]

        task_id = f"done_{uuid.uuid4().hex[:12]}"
        pdf_path = TEST_DB.parent / f"{task_id}.pdf"
        pdf_path.write_bytes(b"%PDF-1.4\n% kidbook test\n")
        self.addCleanup(lambda: pdf_path.exists() and pdf_path.unlink())

        app_module.app_db.create_book_task(
            task_id=task_id,
            user_id=user_id,
            child_id=None,
            order_id=None,
            source="web",
            page_count=12,
            api_choice="ark",
            input_data={"child_name": "小涵", "book_title": "小涵和月亮船"},
            status="done",
        )
        app_module.app_db.update_book_task(task_id, status="done", output_pdf_path=str(pdf_path))

        books_response = client.get("/api/web/books")
        self.assertEqual(books_response.status_code, 200)
        books = books_response.get_json()["books"]
        book = next(item for item in books if item["task_id"] == task_id)
        self.assertEqual(book["title"], "小涵和月亮船")
        self.assertIn(f"/d/{task_id}?token=", book["download_url"])
        self.assertNotIn("dummy", book["download_url"])

        parsed = urlparse(book["download_url"])
        download_response = client.get(f"{parsed.path}?{parsed.query}")
        self.assertEqual(download_response.status_code, 200)
        self.assertEqual(download_response.data, b"%PDF-1.4\n% kidbook test\n")
        download_response.close()

    def test_pending_book_order_is_editable_library_draft_and_can_resume_payment(self):
        client = app_module.app.test_client()
        self.assertEqual(client.post("/api/web/init").status_code, 200)
        with client.session_transaction() as session_data:
            user_id = session_data["web_user_id"]

        order_id = app_module.app_db.create_order(
            user_id=user_id,
            status="pending_payment",
            amount_cents=5990,
            provider="wechat_pay",
            product_code="book_generation",
            page_count=12,
            edition="electronic",
            draft={
                "book_title": "小涵的云朵旅行",
                "child_name": "小涵",
                "child_age": "5岁",
                "child_gender": "女",
                "photo_paths": ["private/photo.png"],
            },
            metadata={"source": "web", "payment_provider": "wechat"},
        )
        order = app_module.app_db.get_order(order_id)

        library = client.get("/api/web/books").get_json()
        self.assertTrue(library["success"])
        draft = next(item for item in library["drafts"] if item["order_no"] == order["order_no"])
        self.assertEqual(draft["title"], "小涵的云朵旅行")

        detail = client.get(f"/api/web/orders/{order['order_no']}/draft").get_json()
        self.assertTrue(detail["success"])
        self.assertEqual(detail["draft"]["child_name"], "小涵")
        self.assertNotIn("photo_paths", detail["draft"])

        payment_link = SimpleNamespace(method="native", payment_url="weixin://pay/test", expires_in_seconds=7200)
        with patch.object(app_module.web_payments, "create_web_payment", return_value=payment_link):
            payment = client.post(f"/api/web/orders/{order['order_no']}/pay").get_json()
        self.assertTrue(payment["success"])
        self.assertEqual(payment["order_no"], order["order_no"])
        self.assertEqual(payment["payment"]["url"], "weixin://pay/test")

        app_module.app_db.mark_order_paid(order_id, provider_trade_no="test-paid")
        refreshed_library = client.get("/api/web/books").get_json()
        self.assertNotIn(order["order_no"], [item["order_no"] for item in refreshed_library["drafts"]])

    def test_form_title_suggestion_endpoint_is_removed(self):
        client = app_module.app.test_client()
        self.assertEqual(client.post("/api/web/init").status_code, 200)
        self.assertEqual(client.post("/api/web/book-title", json={}).status_code, 404)

    def test_web_reader_returns_pages_and_supports_both_explanation_scopes(self):
        client = app_module.app.test_client()
        self.assertEqual(client.post("/api/web/init").status_code, 200)
        with client.session_transaction() as session_data:
            user_id = session_data["web_user_id"]

        task_id = f"reader_{uuid.uuid4().hex[:12]}"
        pdf_path = TEST_DB.parent / f"{task_id}.pdf"
        page_image_path = TEST_DB.parent / f"{task_id}.png"
        audio_path = TEST_DB.parent / f"{task_id}.mp3"
        checkpoint_dir = Path(app_module.DATA_DIR) / task_id / "sessions"
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(b"%PDF-1.4\n% reader test\n")
        page_image_path.write_bytes(b"\x89PNG\r\n\x1a\nreader-test")
        audio_path.write_bytes(b"RIFFreader-test")
        (checkpoint_dir / "checkpoint.json").write_text(
            """
            {
              "pages": [
                {"page_num": 1, "scenes": [
                  {"text": "小雨第一次走进森林。", "image_desc": "小雨站在森林入口。"},
                  {"text": "她遇见了一只发光的蝴蝶。", "image_desc": "蝴蝶飞在树叶之间。"}
                ]}
              ]
            }
            """,
            encoding="utf-8",
        )
        self.addCleanup(lambda: pdf_path.exists() and pdf_path.unlink())
        self.addCleanup(lambda: page_image_path.exists() and page_image_path.unlink())
        self.addCleanup(lambda: audio_path.exists() and audio_path.unlink())
        self.addCleanup(lambda: shutil.rmtree(checkpoint_dir.parents[0], ignore_errors=True))

        app_module.app_db.create_book_task(
            task_id=task_id,
            user_id=user_id,
            child_id=None,
            order_id=None,
            source="web",
            page_count=2,
            api_choice="ark",
            input_data={"child_name": "小雨"},
            status="done",
        )
        app_module.app_db.update_book_task(task_id, status="done", output_pdf_path=str(pdf_path))

        with patch.object(
            app_module.rate_limiter,
            "check",
            return_value=SimpleNamespace(allowed=False, retry_after=10),
        ):
            limited = client.get(f"/api/web/books/{task_id}/pages/1")
        self.assertEqual(limited.status_code, 429)
        detail = client.get(f"/api/web/books/{task_id}/detail")
        self.assertEqual(detail.status_code, 200)
        book = detail.get_json()["book"]
        self.assertEqual(book["title"], "小雨的绘本")
        self.assertEqual(book["page_count"], 2)
        self.assertEqual(book["pages"][0]["text"], "小雨第一次走进森林。")
        self.assertEqual(book["pages"][1]["image_url"], f"/api/web/books/{task_id}/pages/2")

        with patch.object(app_module.book_reader, "get_page_image", return_value=str(page_image_path)):
            page_response = client.get(f"/api/web/books/{task_id}/pages/1")
        self.assertEqual(page_response.status_code, 200)
        self.assertEqual(page_response.mimetype, "image/png")
        page_response.close()

        with (
            patch.object(app_module.chat_agent, "explain_book", return_value="这是一个关于勇气的故事。") as explain,
            patch.object(app_module.tts_service, "synthesize", return_value=str(audio_path)),
        ):
            current_page = client.post(
                f"/api/web/books/{task_id}/explain",
                json={"scope": "page", "page_num": 2, "question": "蝴蝶在做什么？"},
            )
            whole_book = client.post(
                f"/api/web/books/{task_id}/explain",
                json={"scope": "book", "page_num": 1, "question": "这个故事告诉我们什么？"},
            )
            custom_question = client.post(
                f"/api/web/books/{task_id}/explain",
                json={"scope": "auto", "page_num": 1, "question": "为什么蝴蝶会发光？"},
            )

        self.assertEqual(current_page.status_code, 200)
        self.assertEqual(current_page.get_json()["scope"], "page")
        self.assertEqual(whole_book.status_code, 200)
        self.assertEqual(whole_book.get_json()["scope"], "book")
        self.assertEqual(custom_question.status_code, 200)
        self.assertEqual(custom_question.get_json()["scope"], "auto")
        self.assertEqual(explain.call_count, 3)
        # 文字讲解免费；未开启语音开关时不生成音频，避免白烧 TTS 额度
        self.assertEqual(current_page.get_json()["audio_url"], "")
        self.assertFalse(current_page.get_json()["voice_locked"])

        # 开了语音开关但不是会员：仍返回文字答案，只标记 voice_locked
        with (
            patch.object(app_module.chat_agent, "explain_book", return_value="这是一个关于勇气的故事。"),
            patch.object(app_module.tts_service, "synthesize", return_value=str(audio_path)),
            patch.object(app_module.tts_service, "availability_status", return_value="available"),
        ):
            trial = client.post(
                f"/api/web/books/{task_id}/explain",
                json={"scope": "page", "page_num": 2, "question": "蝴蝶在做什么？", "want_audio": True},
            )
        self.assertEqual(trial.status_code, 200)
        self.assertTrue(trial.get_json()["answer"])
        self.assertFalse(trial.get_json()["voice_locked"])
        self.assertIn(f"/api/web/audio/{audio_path.name}", trial.get_json()["audio_url"])
        self.assertEqual(trial.get_json()["voice_trial_remaining"], 2)

        # 开通 VIP 后同一请求应返回音频
        app_module.app_db.grant_membership(user_id, "vip", 31)
        with (
            patch.object(app_module.chat_agent, "explain_book", return_value="这是一个关于勇气的故事。"),
            patch.object(app_module.tts_service, "synthesize", return_value=str(audio_path)),
            patch.object(app_module.tts_service, "availability_status", return_value="available"),
        ):
            unlocked = client.post(
                f"/api/web/books/{task_id}/explain",
                json={"scope": "page", "page_num": 2, "question": "蝴蝶在做什么？", "want_audio": True},
            )
        self.assertEqual(unlocked.status_code, 200)
        self.assertFalse(unlocked.get_json()["voice_locked"])
        self.assertIn(f"/api/web/audio/{audio_path.name}", unlocked.get_json()["audio_url"])

        other_client = app_module.app.test_client()
        self.assertEqual(other_client.post("/api/web/init").status_code, 200)
        self.assertEqual(other_client.get(f"/api/web/books/{task_id}/detail").status_code, 404)


class CommunityFlowTest(unittest.TestCase):
    """社区公开、互动与花朵账本的第一版闭环。"""

    def test_community_page_keeps_existing_navigation_and_renders(self):
        page = app_module.app.test_client().get("/community")
        self.assertEqual(page.status_code, 200)
        content = page.get_data(as_text=True)
        self.assertIn("绘本社区", content)
        self.assertIn("操作教程", content)
        self.assertIn("绘本馆", content)

    def _client_for(self, user_id):
        client = app_module.app.test_client()
        with client.session_transaction() as session_data:
            session_data["web_user_id"] = user_id
            session_data["csrf_token"] = f"community-{uuid.uuid4().hex}"
        return client

    @staticmethod
    def _post(client, path, payload=None):
        with client.session_transaction() as session_data:
            token = session_data["csrf_token"]
        return client.post(path, json=payload, headers={"X-CSRF-Token": token})

    def test_owner_can_publish_and_withdraw_completed_book(self):
        owner_id = app_module.app_db.ensure_user("web", f"community-owner-{uuid.uuid4().hex[:10]}")
        task_id = f"community_{uuid.uuid4().hex[:12]}"
        app_module.app_db.create_book_task(
            task_id=task_id, user_id=owner_id, child_id=None, order_id=None, source="web",
            page_count=12, api_choice="ark",
            input_data={"child_name": "小涵", "book_title": "小涵的星星旅行"}, status="done",
        )
        owner = self._client_for(owner_id)

        unconfirmed = self._post(owner, f"/api/web/books/{task_id}/community", {"is_public": True})
        self.assertEqual(unconfirmed.status_code, 400)

        published = self._post(
            owner, f"/api/web/books/{task_id}/community", {"is_public": True, "confirmed": True}
        )
        self.assertEqual(published.status_code, 200)
        self.assertTrue(published.get_json()["community"]["is_public"])

        listing = owner.get("/api/web/community/books").get_json()["books"]
        self.assertTrue(any(item["task_id"] == task_id for item in listing))

        hidden = self._post(owner, f"/api/web/books/{task_id}/community", {"is_public": False})
        self.assertEqual(hidden.status_code, 200)
        self.assertFalse(hidden.get_json()["community"]["is_public"])
        self.assertFalse(any(item["task_id"] == task_id for item in owner.get("/api/web/community/books").get_json()["books"]))

    def test_like_and_flower_transfer_allow_self_interaction(self):
        owner_id = app_module.app_db.ensure_user("web", f"community-author-{uuid.uuid4().hex[:10]}")
        reader_id = app_module.app_db.ensure_user("web", f"community-reader-{uuid.uuid4().hex[:10]}")
        task_id = f"community_{uuid.uuid4().hex[:12]}"
        app_module.app_db.create_book_task(
            task_id=task_id, user_id=owner_id, child_id=None, order_id=None, source="web",
            page_count=12, api_choice="ark", input_data={"child_name": "小雨"}, status="done",
        )
        owner = self._client_for(owner_id)
        reader = self._client_for(reader_id)
        self._post(owner, f"/api/web/books/{task_id}/community", {"is_public": True, "confirmed": True})
        card = next(item for item in reader.get("/api/web/community/books").get_json()["books"] if item["task_id"] == task_id)

        self.assertEqual(self._post(reader, f"/api/web/community/books/{card['id']}/like").get_json()["like_count"], 1)
        self.assertTrue(self._post(reader, "/api/web/flowers/daily-claim").get_json()["claimed"])
        sent = self._post(reader, f"/api/web/community/books/{card['id']}/flowers", {"amount": 1})
        self.assertEqual(sent.status_code, 200)
        self.assertEqual(sent.get_json()["balance"], 0)
        self.assertEqual(owner.get("/api/web/flowers").get_json()["balance"], 1)

        own_like = self._post(owner, f"/api/web/community/books/{card['id']}/like")
        self.assertEqual(own_like.status_code, 200)
        self.assertTrue(own_like.get_json()["liked"])
        self.assertEqual(own_like.get_json()["like_count"], 2)
        own_flowers = self._post(owner, f"/api/web/community/books/{card['id']}/flowers", {"amount": 1})
        self.assertEqual(own_flowers.status_code, 200)
        self.assertEqual(own_flowers.get_json()["balance"], 1)
        self.assertEqual(own_flowers.get_json()["flower_count"], 2)

    def test_community_reader_uses_own_reader_entitlements(self):
        """公开绘本可使用阅读者自己的讲解和朗读权益，不借用作者账号。"""
        owner_id = app_module.app_db.ensure_user("web", f"community-owner-{uuid.uuid4().hex[:10]}")
        reader_id = app_module.app_db.ensure_user("web", f"community-reader-{uuid.uuid4().hex[:10]}")
        task_id = f"community_{uuid.uuid4().hex[:12]}"
        app_module.app_db.create_book_task(
            task_id=task_id, user_id=owner_id, child_id=None, order_id=None, source="web",
            page_count=12, api_choice="ark", input_data={"child_name": "小雨"}, status="done",
        )
        owner = self._client_for(owner_id)
        reader = self._client_for(reader_id)
        app_module.app_db.grant_membership(reader_id, "vip", 31)
        self._post(owner, f"/api/web/books/{task_id}/community", {"is_public": True, "confirmed": True})
        pages = [{"page_num": 1, "text": "小雨在花园里读故事。", "image_description": "花园"}]

        with (
            patch.object(app_module.book_reader, "get_page_content", return_value=pages),
            patch.object(app_module.chat_agent, "explain_book", return_value="这是一个温暖的故事。"),
            patch.object(app_module.tts_service, "availability_status", return_value="coming_soon"),
        ):
            explained = self._post(reader, f"/api/web/books/{task_id}/explain", {
                "scope": "page", "page_num": 1, "question": "发生了什么？",
            })
            narrated = self._post(reader, f"/api/web/books/{task_id}/pages/1/narration", {
                "voice_id": app_module.DEFAULT_VOICE,
            })

        self.assertEqual(explained.status_code, 200)
        self.assertTrue(explained.get_json()["success"])
        self.assertEqual(narrated.status_code, 200)
        self.assertTrue(narrated.get_json()["success"])

    def test_mock_flower_purchase_is_paid_and_granted_once(self):
        user_id = app_module.app_db.ensure_user("web", f"community-flower-{uuid.uuid4().hex[:10]}")
        client = self._client_for(user_id)
        with (
            patch.object(app_module, "GLOBAL_FREE_BETA", False),
            patch.object(app_module, "ALIPAY_ENABLED", True),
            patch.object(app_module, "MOCK_ALIPAY_PAY", True),
        ):
            purchased = self._post(client, "/api/web/flowers/purchase", {"payment_provider": "alipay"})
        self.assertEqual(purchased.status_code, 200)
        self.assertFalse(purchased.get_json()["requires_payment"])
        self.assertEqual(purchased.get_json()["balance"], 10)
        self.assertEqual(client.get("/api/web/flowers").get_json()["balance"], 10)


class MembershipTest(unittest.TestCase):
    """会员开通、续费、过期降级。

    过期判定放在读取侧，所以这里直接改库里的 expires_at 就能验证，
    不依赖任何定时任务。
    """

    def setUp(self):
        self.db = app_module.app_db
        self.user_id = self.db.ensure_user("web", f"member-{uuid.uuid4().hex[:10]}")

    def _set_expiry(self, when):
        from backend.core.datastore import Membership
        from sqlalchemy import select as sa_select

        with self.db.session_scope() as session:
            row = session.scalar(sa_select(Membership).where(Membership.user_id == self.user_id))
            row.expires_at = when

    def test_new_user_is_normal(self):
        membership = self.db.get_membership(self.user_id)
        self.assertEqual(membership["level"], "normal")
        self.assertFalse(membership["expired"])

    def test_grant_activates_and_sets_expiry(self):
        self.db.grant_membership(self.user_id, "vip", 31)
        membership = self.db.get_membership(self.user_id)
        self.assertEqual(membership["level"], "vip")
        self.assertFalse(membership["expired"])
        self.assertGreater(membership["expires_at"], datetime.utcnow())

    def test_expired_membership_degrades_to_normal(self):
        """核心回归点：到期后必须自动按 normal 处理，否则月卡等于永久卡。"""
        self.db.grant_membership(self.user_id, "vip", 31)
        self._set_expiry(datetime.utcnow() - timedelta(seconds=1))

        membership = self.db.get_membership(self.user_id)
        self.assertEqual(membership["level"], "normal")
        self.assertEqual(membership["raw_level"], "vip")
        self.assertTrue(membership["expired"])

        # 权益也要跟着收回
        entitlements = EntitlementService(self.db)
        self.assertFalse(entitlements.has(self.user_id, "voice_explain"))

    def test_renewal_extends_from_remaining_time(self):
        self.db.grant_membership(self.user_id, "vip", 31)
        first = self.db.get_membership(self.user_id)["expires_at"]
        self.db.grant_membership(self.user_id, "vip", 31)
        second = self.db.get_membership(self.user_id)["expires_at"]
        # 续费应在原到期日上顺延，而不是从今天重算
        self.assertGreater(second, first + timedelta(days=30))

    def test_monthly_and_yearly_memberships_use_calendar_dates(self):
        with patch("core.datastore.utc_now", return_value=datetime(2026, 8, 9, 10, 30)):
            self.db.grant_membership(self.user_id, "vip", 31, "monthly")
        monthly_expiry = self.db.get_membership(self.user_id)["expires_at"]
        self.assertEqual(monthly_expiry, datetime(2026, 9, 9, 10, 30))

        with patch("core.datastore.utc_now", return_value=datetime(2026, 8, 9, 10, 30)):
            self.db.grant_membership(self.user_id, "vip", 366, "yearly")
        yearly_expiry = self.db.get_membership(self.user_id)["expires_at"]
        self.assertEqual(yearly_expiry, datetime(2027, 9, 9, 10, 30))

    def test_expired_renewal_restarts_from_now(self):
        """过期很久的会员续费，不应把早已流逝的时间也算进去。"""
        self.db.grant_membership(self.user_id, "vip", 31)
        self._set_expiry(datetime.utcnow() - timedelta(days=200))
        self.db.grant_membership(self.user_id, "vip", 31)
        expires = self.db.get_membership(self.user_id)["expires_at"]
        self.assertGreater(expires, datetime.utcnow() + timedelta(days=30))
        self.assertLess(expires, datetime.utcnow() + timedelta(days=32))

    def test_buying_lower_tier_does_not_downgrade_svip(self):
        """SVIP 误买 VIP 月卡时只延长时长，不能掉等级。"""
        self.db.grant_membership(self.user_id, "svip", 31)
        self.db.grant_membership(self.user_id, "vip", 31)
        self.assertEqual(self.db.get_membership(self.user_id)["level"], "svip")

    def test_entitlements_follow_level(self):
        entitlements = EntitlementService(self.db)
        self.assertTrue(entitlements.has(self.user_id, "text_explain"))
        self.assertFalse(entitlements.has(self.user_id, "voice_explain"))
        self.assertEqual(entitlements.get_limit(self.user_id, "max_books"), 5)

        self.db.grant_membership(self.user_id, "vip", 31)
        self.assertTrue(entitlements.has(self.user_id, "voice_explain"))
        self.assertFalse(entitlements.has(self.user_id, "voice_clone"))
        self.assertEqual(entitlements.get_limit(self.user_id, "max_books"), 15)

        order_id = self.db.create_order(
            user_id=self.user_id, status="pending_payment", amount_cents=26900,
            provider="mock", product_code="voice_clone_slot",
        )
        self.db.mark_order_paid(order_id, "test-clone-access")
        self.assertTrue(entitlements.has(self.user_id, "voice_clone"))

        self.db.grant_membership(self.user_id, "svip", 31)
        self.assertTrue(entitlements.has(self.user_id, "voice_clone"))
        self.assertEqual(entitlements.get_limit(self.user_id, "max_books"), 30)

    def test_free_voice_trials_are_global_per_user(self):
        entitlements = EntitlementService(self.db)
        self.assertEqual(
            entitlements.get_voice_access(self.user_id, "voice_explain")["remaining"], 3
        )
        for remaining in (2, 1, 0):
            result = entitlements.consume_voice_trial(self.user_id, "voice_explain")
            self.assertEqual(result["remaining"], remaining)

        self.assertFalse(entitlements.get_voice_access(self.user_id, "voice_explain")["allowed"])
        # 语音提问和语音讲解分别计算，消耗讲解额度不影响提问额度。
        self.assertEqual(
            entitlements.get_voice_access(self.user_id, "voice_qa")["remaining"], 3
        )
        other_user = self.db.ensure_user("web", f"member-{uuid.uuid4().hex[:10]}")
        self.assertEqual(
            entitlements.get_voice_access(other_user, "voice_explain")["remaining"], 3
        )

    def test_svip_not_sold_until_clone_is_ready(self):
        """声音复刻注册接口没对接前，SVIP 不能被买到。"""
        with patch.object(membership_pricing, "SVIP_SALES_ENABLED", False):
            with self.assertRaises(ValueError):
                membership_pricing.get_membership_plan("svip_monthly")
            codes = [p["code"] for p in membership_pricing.list_membership_plans()]
            self.assertNotIn("svip_monthly", codes)
            self.assertIn("vip_monthly", codes)

    def test_web_membership_order_grants_in_mock_mode(self):
        client = app_module.app.test_client()
        self.assertEqual(client.post("/api/web/init").status_code, 200)
        with client.session_transaction() as sess:
            uid = sess["web_user_id"]

        response = client.post("/api/web/membership/order", json={"plan_code": "vip_monthly"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["level"], "vip")
        self.assertEqual(app_module.app_db.get_membership(uid)["level"], "vip")

    def test_web_membership_order_rejects_unknown_plan(self):
        client = app_module.app.test_client()
        client.post("/api/web/init")
        response = client.post("/api/web/membership/order", json={"plan_code": "does_not_exist"})
        self.assertEqual(response.status_code, 400)


class VoiceCatalogTest(unittest.TestCase):
    def test_tts_text_limit_is_strict(self):
        text = "小熊" * 150
        limited = TtsService._limit_text(text)
        self.assertLessEqual(len(limited), tts_service_module.EXPLAIN_MAX_CHARS)
        self.assertTrue(limited.endswith("。"))

    def test_default_voice_is_in_catalog(self):
        self.assertTrue(voices.is_valid_voice(voices.DEFAULT_VOICE))

    def test_resolve_rejects_unknown_voice(self):
        """音色 ID 来自客户端，必须收敛到白名单，否则用户可指定任意付费音色。"""
        self.assertEqual(voices.resolve_voice("../../etc/passwd"), voices.DEFAULT_VOICE)
        self.assertEqual(voices.resolve_voice("zh_female_NOT_REAL"), voices.DEFAULT_VOICE)

    def test_resolve_keeps_valid_voice(self):
        self.assertEqual(
            voices.resolve_voice("zh_male_ruyaqingnian_uranus_bigtts"),
            "zh_male_ruyaqingnian_uranus_bigtts",
        )

    def test_ip_licensed_voices_are_not_offered(self):
        """动画 IP 音色未取得商用授权，不能出现在目录里。"""
        ids = {v["id"] for v in voices.list_voices()}
        self.assertNotIn("zh_male_xionger_uranus_bigtts", ids)
        self.assertNotIn("zh_female_yingtaowanzi_uranus_bigtts", ids)

    def test_select_voice_endpoint_persists_choice(self):
        client = app_module.app.test_client()
        client.post("/api/web/init")
        response = client.post(
            "/api/web/voices/select", json={"voice_id": "zh_female_wenroumama_uranus_bigtts"}
        )
        self.assertEqual(response.status_code, 200)
        listing = client.get("/api/web/voices").get_json()
        self.assertEqual(listing["selected"], "zh_female_wenroumama_uranus_bigtts")
        self.assertTrue(listing["can_use_voice"])  # 免费用户还有语音讲解体验次数
        self.assertTrue(listing["voice_trial"])
        self.assertEqual(listing["voice_trial_remaining"], 3)

    def test_select_voice_endpoint_rejects_unknown(self):
        client = app_module.app.test_client()
        client.post("/api/web/init")
        response = client.post("/api/web/voices/select", json={"voice_id": "hacker_voice"})
        self.assertEqual(response.status_code, 400)


class AsrTest(unittest.TestCase):
    """语音提问的权限卡点与输入校验。协议本身待文档确认，这里只测能测的部分。"""

    def setUp(self):
        self.client = app_module.app.test_client()
        self.client.post("/api/web/init")
        with self.client.session_transaction() as sess:
            self.user_id = sess["web_user_id"]

    def _post_audio(self, payload=b"fake-audio-bytes"):
        return self.client.post(
            "/api/web/asr",
            data={"audio": (io.BytesIO(payload), "q.webm", "audio/webm")},
            content_type="multipart/form-data",
        )

    def test_mock_mode_never_returns_a_fake_question(self):
        with patch.object(
            app_module.asr_service, "availability_status", return_value="coming_soon"
        ):
            response = self._post_audio()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["voice_status"], "coming_soon")
        self.assertIn("手动输入", response.get_json()["error"])

    def test_free_user_can_transcribe_three_times(self):
        with (
            patch.object(app_module.asr_service, "availability_status", return_value="available"),
            patch.object(app_module.asr_service, "transcribe", return_value="蝴蝶为什么会发光？"),
        ):
            response = self._post_audio()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["text"], "蝴蝶为什么会发光？")
        self.assertEqual(response.get_json()["voice_trial_remaining"], 2)

    def test_rejects_oversized_recording(self):
        """按住不放会烧识别时长，超限必须在读完前就拒掉。"""
        app_module.app_db.grant_membership(self.user_id, "vip", 31)
        oversized = b"x" * (app_module.ASR_MAX_AUDIO_BYTES + 100)
        with patch.object(app_module.asr_service, "availability_status", return_value="available"):
            self.assertEqual(self._post_audio(oversized).status_code, 413)

    def test_rejects_missing_audio(self):
        app_module.app_db.grant_membership(self.user_id, "vip", 31)
        with patch.object(app_module.asr_service, "availability_status", return_value="available"):
            response = self.client.post("/api/web/asr", data={}, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 400)

    def test_real_mode_reports_missing_config(self):
        from backend.explain.asr_service import AsrError, AsrService

        with patch.multiple(
            asr_service_module,
            VOLCANO_ASR_RESOURCE_ID="",
            VOLCANO_ASR_WS_URL="",
        ):
            with self.assertRaises(AsrError) as ctx:
                AsrService(mock=False).transcribe(b"audio")
            self.assertIn("配置不完整", str(ctx.exception))


class AsrProtocolTest(unittest.TestCase):
    """sauc 二进制分帧。这套协议和 TTS 的 volcano_protocols 完全不同，单独验。"""

    def test_config_frame_header_bits(self):
        frame = asr_protocol.build_config_frame({"user": {"uid": "x"}})
        self.assertEqual(frame[0], (0b0001 << 4) | 0b0001)          # v1 + 4字节头
        self.assertEqual(frame[1] >> 4, asr_protocol.FULL_CLIENT_REQUEST)
        self.assertEqual(frame[2] >> 4, asr_protocol.SERIALIZATION_JSON)
        self.assertEqual(frame[2] & 0x0F, asr_protocol.COMPRESSION_GZIP)

    def test_audio_frame_marks_last_packet(self):
        """末包必须带负包标记，否则服务端会一直等后续音频直到超时。"""
        middle = asr_protocol.build_audio_frame(b"\x00\x01", False)
        last = asr_protocol.build_audio_frame(b"\x00\x01", True)
        self.assertEqual(middle[1] & 0x0F, asr_protocol.FLAG_NO_SEQUENCE)
        self.assertEqual(last[1] & 0x0F, asr_protocol.FLAG_LAST_NO_SEQUENCE)
        # 音频是裸字节，序列化位必须是 raw
        self.assertEqual(last[2] >> 4, asr_protocol.SERIALIZATION_RAW)

    def _server_frame(self, payload_obj, flags, compression=asr_protocol.COMPRESSION_GZIP):
        raw = json.dumps(payload_obj).encode()
        if compression == asr_protocol.COMPRESSION_GZIP:
            raw = gzip.compress(raw)
        header = bytes([
            0x11,
            (asr_protocol.FULL_SERVER_RESPONSE << 4) | flags,
            (asr_protocol.SERIALIZATION_JSON << 4) | compression,
            0x00,
        ])
        body = b""
        if flags in (asr_protocol.FLAG_POSITIVE_SEQUENCE, asr_protocol.FLAG_NEGATIVE_SEQUENCE):
            body += struct.pack(">i", 1)
        return header + body + struct.pack(">I", len(raw)) + raw

    def test_parses_result_with_sequence(self):
        data = self._server_frame(
            {"result": {"text": "小熊在森林里"}}, asr_protocol.FLAG_POSITIVE_SEQUENCE
        )
        frame = asr_protocol.parse_frame(data)
        self.assertEqual(frame.payload["result"]["text"], "小熊在森林里")
        self.assertEqual(frame.sequence, 1)
        self.assertFalse(frame.is_last)

    def test_parses_final_frame_without_sequence(self):
        data = self._server_frame({"result": {"text": "完整结果"}}, asr_protocol.FLAG_LAST_NO_SEQUENCE)
        frame = asr_protocol.parse_frame(data)
        self.assertTrue(frame.is_last)
        self.assertEqual(frame.payload["result"]["text"], "完整结果")

    def test_error_frame_raises_with_code(self):
        """错误帧结构和正常帧不同：header 后是错误码而非 sequence。"""
        message = gzip.compress(b"empty audio")
        data = (
            bytes([0x11, (asr_protocol.SERVER_ERROR << 4) | 0, (0 << 4) | 1, 0x00])
            + struct.pack(">I", 45000002)
            + struct.pack(">I", len(message))
            + message
        )
        with self.assertRaises(asr_protocol.AsrProtocolError) as ctx:
            asr_protocol.parse_frame(data)
        self.assertEqual(ctx.exception.code, 45000002)

    def test_service_maps_error_code_to_friendly_message(self):
        from backend.explain.asr_service import AsrService

        exc = asr_protocol.AsrProtocolError("empty audio", code=45000002)
        self.assertIn("麦克风", AsrService._friendly_error(exc))

    def test_audio_is_split_into_200ms_chunks(self):
        """官方要求单包 100~200ms，整段直接发会影响性能。"""
        from backend.explain.asr_service import AsrService, PCM_CHUNK_BYTES

        chunks = AsrService._split(b"x" * (PCM_CHUNK_BYTES * 2 + 10))
        self.assertEqual(len(chunks), 3)
        self.assertEqual(len(chunks[0]), PCM_CHUNK_BYTES)
        self.assertEqual(len(chunks[-1]), 10)


def _reset_voice_clone_state():
    """清空槽位与排队记录。

    槽位是全局资源：残留的空闲槽位会让「提交后应该排队」的用例直接被训练掉，
    残留的排队记录会污染批次数量判断。
    """
    from backend.core.datastore import VoiceCloneRequest, VoiceSlot
    from sqlalchemy import delete as sa_delete

    with app_module.app_db.session_scope() as session:
        session.execute(sa_delete(VoiceSlot))
        session.execute(sa_delete(VoiceCloneRequest))


class VoiceCloneTest(unittest.TestCase):
    """声音复刻的排队、槽位归属，以及「试听确认前不得用于合成」的保护。"""

    def setUp(self):
        _reset_voice_clone_state()
        self.client = app_module.app.test_client()
        self.assertEqual(self.client.get("/").status_code, 200)
        with self.client.session_transaction() as sess:
            self.csrf_headers = {"X-CSRF-Token": sess["csrf_token"]}
        self.assertEqual(
            self.client.post("/api/web/init", headers=self.csrf_headers).status_code,
            200,
        )
        with self.client.session_transaction() as sess:
            self.user_id = sess["web_user_id"]

    def _upload(self, payload=b"fake-wav-bytes", name="妈妈"):
        # 复刻是待开放功能，测试里显式打开开关
        with patch.object(app_module, "ENABLE_VOICE_CLONE", True):
            return self.client.post(
                "/api/web/voice-clone",
                data={
                    "audio": (io.BytesIO(payload), "s.wav", "audio/wav"),
                    "name": name,
                    "voice_clone_consent": "yes",
                },
                content_type="multipart/form-data",
                headers=self.csrf_headers,
            )

    def _grant_clone_purchase(self):
        order_id = app_module.app_db.create_order(
            user_id=self.user_id, status="pending_payment", amount_cents=26900,
            provider="mock", product_code="voice_clone_slot",
        )
        app_module.app_db.mark_order_paid(order_id, "test-clone-access")

    def _complete_clone(self):
        """走完「排队 → 采购槽位 → 训练」，返回训练结果。"""
        app_module.app_db.grant_membership(self.user_id, "svip", 31)
        self._grant_clone_purchase()
        self._upload()
        # S_ 是平台保留前缀；测试槽位也必须符合真实平台命名规则。
        slot = f"KidBookAISlot{uuid.uuid4().hex[:10]}"
        app_module.app_db.add_voice_slots([slot], batch_no="t", unit_price_cents=13800)
        # 测试只验证队列状态机，不应消耗真实复刻接口额度。
        with patch.object(
            app_module.clone_service,
            "clone",
            return_value=clone_service_module.ClonedVoice(
                voice_id=slot, name="测试音色", status="pending"
            ),
        ):
            app_module.clone_queue.process_queue()
        return slot

    def test_feature_flag_gates_everything(self):
        """前期不开放：即使是 SVIP，开关关着也不能提交。"""
        app_module.app_db.grant_membership(self.user_id, "svip", 31)
        with patch.object(app_module, "ENABLE_VOICE_CLONE", False):
            response = self.client.post(
                "/api/web/voice-clone",
                data={"audio": (io.BytesIO(b"x"), "s.wav", "audio/wav")},
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 403)

    def test_requires_paid_vip_or_svip_access(self):
        app_module.app_db.grant_membership(self.user_id, "vip", 31)
        self.assertEqual(self._upload().status_code, 403)
        self._grant_clone_purchase()
        self.assertEqual(self._upload().status_code, 200)

    def test_submission_enters_queue_not_immediate_training(self):
        """槽位按下单量阶梯计价，必须攒批采购，所以提交后是排队而非立即训练。"""
        app_module.app_db.grant_membership(self.user_id, "svip", 31)
        self._grant_clone_purchase()
        data = self._upload().get_json()
        self.assertTrue(data["queued"])
        self.assertEqual(data["status"], "queued")
        self.assertGreaterEqual(data["queue_position"], 1)
        self.assertEqual(data["max_wait_hours"], app_module.CLONE_MAX_WAIT_HOURS)
        # 排队期间还不能用于讲解
        self.assertTrue(voices.is_valid_voice(app_module._user_explain_voice(self.user_id)))

    def test_resubmission_keeps_original_deadline(self):
        """重录不该把自己排到队尾，否则反复调整的用户永远排不上。"""
        app_module.app_db.grant_membership(self.user_id, "svip", 31)
        self._grant_clone_purchase()
        first = app_module.app_db.get_voice_clone_request(self.user_id)
        self._upload()
        first = app_module.app_db.get_voice_clone_request(self.user_id)
        self._upload(payload=b"second-take")
        second = app_module.app_db.get_voice_clone_request(self.user_id)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["deadline_at"], second["deadline_at"])

    def test_training_runs_once_slots_arrive(self):
        slot = self._complete_clone()
        row = app_module.app_db.get_voice_clone_request(self.user_id)
        self.assertEqual(row["status"], "pending_confirm")
        self.assertEqual(row["speaker_id"], slot)
        voice = app_module._get_cloned_voice(self.user_id)
        self.assertEqual(voice["voice_id"], slot)
        self.assertEqual(voice["status"], "pending")
        # 训练完成后录音样本必须删除——那是家长声纹
        self.assertFalse(os.path.isfile(row["audio_path"]))

    def test_trained_voice_can_be_confirmed_and_selected_for_synthesis(self):
        slot = self._complete_clone()

        response = self.client.post(
            "/api/web/voice-clone/confirm", headers=self.csrf_headers
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["voice"]["status"], "active")
        catalog = self.client.get("/api/web/voices").get_json()
        self.assertTrue(catalog["custom_voice"]["allowed"])
        selected = self.client.post(
            "/api/web/voices/select", json={"voice_id": slot}, headers=self.csrf_headers
        )
        self.assertEqual(selected.status_code, 200)
        self.assertEqual(app_module._user_explain_voice(self.user_id), slot)

    def test_delete_failed_clone_removes_recording_and_marks_request_deleted(self):
        audio_dir = Path(app_module.DATA_DIR) / "voice_samples"
        audio_dir.mkdir(parents=True, exist_ok=True)
        audio_path = audio_dir / f"failed_clone_{uuid.uuid4().hex}.wav"
        audio_path.write_bytes(b"RIFFtest-audio")
        self.addCleanup(lambda: audio_path.unlink(missing_ok=True))
        row = app_module.app_db.create_voice_clone_request(self.user_id, str(audio_path))
        app_module.app_db.update_voice_clone_request(row["id"], status="failed")

        deleted = self.client.delete("/api/web/voice-clone", headers=self.csrf_headers)

        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(audio_path.exists())
        request = app_module.app_db.get_voice_clone_request(self.user_id)
        self.assertEqual(request["status"], "deleted")

    def test_slot_is_not_shared_between_users(self):
        """两个用户不能拿到同一个槽位，否则后者会覆盖前者的声纹。"""
        app_module.app_db.add_voice_slots([f"S_a_{uuid.uuid4().hex[:8]}", f"S_b_{uuid.uuid4().hex[:8]}"])
        a = app_module.app_db.ensure_user("web", f"slot-a-{uuid.uuid4().hex[:8]}")
        b = app_module.app_db.ensure_user("web", f"slot-b-{uuid.uuid4().hex[:8]}")
        slot_a = app_module.app_db.claim_voice_slot(a)
        slot_b = app_module.app_db.claim_voice_slot(b)
        self.assertNotEqual(slot_a["speaker_id"], slot_b["speaker_id"])
        # 同一用户再次申领拿回自己那个槽（含 15 次训练机会，重录复用）
        self.assertEqual(app_module.app_db.claim_voice_slot(a)["speaker_id"], slot_a["speaker_id"])

    def test_generated_id_matches_platform_naming_rules(self):
        """命名不合规会白白消耗一次训练次数，必须本地先挡住。"""
        for user_id in (1, 42, 999999):
            speaker_id = clone_service_module.VoiceCloneService.build_custom_speaker_id(user_id)
            self.assertRegex(speaker_id, r"^[A-Za-z][A-Za-z0-9_-]{7,255}$")
            self.assertFalse(speaker_id[-1] in "-_")
            # 不能命中官方保留前缀/后缀
            self.assertIsNone(clone_service_module._BLOCKED_NAME_RE.match(speaker_id))

    def test_rejects_reserved_names(self):
        service = clone_service_module.VoiceCloneService
        for bad in ("S_abcdefgh", "ab_something", "uranus_voice", "myvoice_bigtts",
                    "1startswithdigit", "endswithunderscore_", "short"):
            with self.assertRaises(clone_service_module.CloneError, msg=bad):
                service.validate_speaker_id(bad)

    def test_rejects_unsupported_audio_format(self):
        service = clone_service_module.VoiceCloneService(mock=True)
        with self.assertRaises(clone_service_module.CloneError):
            service.clone(1, b"data", "妈妈", audio_format="webm",
                          existing_voice_id="S_x")

    def test_prepaid_never_picks_a_slot_on_its_own(self):
        """槽位必须由队列分配。服务层自行挑槽会覆盖别人的声纹。"""
        service = clone_service_module.VoiceCloneService(mock=False)
        with patch.object(clone_service_module, "VOLCANO_CLONE_MODE", "prepaid"):
            with self.assertRaises(clone_service_module.CloneError):
                service._resolve_ids(user_id=1, existing_voice_id="")
            speaker_id, custom = service._resolve_ids(1, existing_voice_id="S_slot_one")
            self.assertEqual(speaker_id, "S_slot_one")
            self.assertEqual(custom, "")


class VoiceSlotPricingTest(unittest.TestCase):
    """阶梯采购决策。核心是「边界上多买更便宜」这个反直觉特性。"""

    def test_buying_past_a_tier_boundary_is_cheaper(self):
        """50 个要 6900 元，51 个只要 4488 元——必须选后者。"""
        plan = slot_pricing.plan_purchase(50)
        self.assertEqual(plan.quantity, 51)
        self.assertEqual(plan.unit_price_cents, 8800)
        self.assertEqual(plan.total_cents, 51 * 8800)
        self.assertEqual(plan.naive_total_cents, 50 * 13800)
        self.assertEqual(plan.saving_cents, 50 * 13800 - 51 * 8800)
        self.assertEqual(plan.spare, 1)

    def test_small_batch_does_not_over_purchase(self):
        """只有 10 人排队时不该为了单价便宜去囤 51 个槽。"""
        plan = slot_pricing.plan_purchase(10)
        self.assertEqual(plan.quantity, 10)
        self.assertEqual(plan.total_cents, 10 * 13800)

    def test_mid_tier_jumps_when_worthwhile(self):
        # 90 个 × 88 = 7920；凑到 101 个 × 58 = 5858，更省
        plan = slot_pricing.plan_purchase(90)
        self.assertEqual(plan.quantity, 101)
        self.assertLess(plan.total_cents, 90 * 8800)

    def test_plan_always_covers_demand(self):
        for count in (1, 7, 49, 50, 51, 99, 100, 101, 150, 199, 201, 800):
            plan = slot_pricing.plan_purchase(count)
            self.assertGreaterEqual(plan.quantity, count, f"count={count}")
            self.assertEqual(plan.unit_price_cents, slot_pricing.unit_price_for(plan.quantity))

    def test_next_tier_hint(self):
        hint = slot_pricing.next_tier_hint(45)
        self.assertEqual(hint["need_more"], 6)
        self.assertEqual(hint["unit_price_cents"], 8800)

    def test_no_plan_for_empty_queue(self):
        self.assertIsNone(slot_pricing.plan_purchase(0))


class VoiceCloneQueueTest(unittest.TestCase):
    """批次触发时机：攒够档位提前下单，但临近 3 天上限必须强制下单。"""

    def setUp(self):
        _reset_voice_clone_state()
        self.db = app_module.app_db
        self.queue = app_module.clone_queue

    def _queue_users(self, count):
        for _ in range(count):
            uid = self.db.ensure_user("web", f"q-{uuid.uuid4().hex[:10]}")
            self.queue.enqueue(uid, b"audio", "妈妈")

    def test_waits_while_batch_is_small(self):
        self._queue_users(3)
        decision = self.queue.evaluate_batch()
        self.assertFalse(decision.should_order)
        self.assertEqual(decision.reason, "waiting")
        self.assertEqual(decision.pending_count, 3)
        # 仍应给出「再等等更划算」的提示
        self.assertIsNotNone(decision.hint)

    def test_deadline_forces_order_even_if_batch_is_small(self):
        """用户最多等待配置的时长，不能为了凑单无限等待。"""
        self._queue_users(2)
        decision = self.queue.evaluate_batch(
            now=datetime.utcnow() + timedelta(hours=app_module.CLONE_MAX_WAIT_HOURS)
        )
        self.assertTrue(decision.should_order)
        self.assertEqual(decision.reason, "deadline")
        self.assertGreaterEqual(decision.plan["quantity"], 2)

    def test_existing_free_slots_reduce_purchase(self):
        self._queue_users(2)
        self.db.add_voice_slots([f"S_free_{uuid.uuid4().hex[:8]}" for _ in range(5)])
        decision = self.queue.evaluate_batch()
        # 空闲槽够用就不用再买
        self.assertEqual(decision.reason, "slots_available")
        self.assertFalse(decision.should_order)

    def test_request_can_only_be_claimed_for_training_once(self):
        user_id = self.db.ensure_user("web", f"claim-{uuid.uuid4().hex[:10]}")
        request = self.db.create_voice_clone_request(user_id, "")

        self.assertTrue(self.db.claim_voice_clone_request_for_training(request["id"]))
        self.assertFalse(self.db.claim_voice_clone_request_for_training(request["id"]))
        self.assertEqual(self.db.get_voice_clone_request(user_id)["status"], "training")

    def test_purchase_alert_reaches_admin(self):
        self._queue_users(2)
        decision = self.queue.evaluate_batch(
            now=datetime.utcnow() + timedelta(hours=app_module.CLONE_MAX_WAIT_HOURS)
        )
        self.queue.raise_purchase_alert(decision)
        alerts = self.db.list_admin_alerts(status="open", limit=20)
        self.assertTrue(any(a["alert_type"] == "voice_slot_purchase_needed" for a in alerts))


class MiniappParityTest(unittest.TestCase):
    """小程序端与网页端的行为一致性。

    此前两端各写各的（小程序里 normal 直接 403、额度硬编码、音色读旧的
    voice_samples 字段），同一个用户在两端体验不同。这里守住对齐结果。
    """

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()

    def setUp(self):
        _reset_voice_clone_state()
        self.user_id = app_module.app_db.ensure_user(
            "miniapp", f"mini-{uuid.uuid4().hex[:10]}"
        )
        from itsdangerous import URLSafeTimedSerializer

        serializer = URLSafeTimedSerializer(app_module.SECRET_KEY, salt="miniapp-token")
        token = serializer.dumps({"user_id": self.user_id, "openid": "o-test"})
        self.headers = {"Authorization": f"Bearer {token}"}

    def _explain(self, want_audio=False):
        task_id = f"mini_{uuid.uuid4().hex[:12]}"
        app_module.app_db.create_book_task(
            task_id=task_id,
            user_id=self.user_id,
            child_id=None,
            order_id=None,
            source="miniapp",
            page_count=1,
            api_choice="mock",
            status="done",
            input_data={
                "book_title": "小熊的森林",
                "child_name": "小熊",
                "storyboard": [{"scenes": [{"text": "小熊走进森林。"}]}],
            },
        )
        with patch.object(app_module.chat_agent, "explain_book", return_value="这是一个关于勇气的故事。"):
            with (
                patch.object(
                    app_module.tts_service,
                    "availability_status",
                    return_value="available",
                ),
                patch.object(app_module.tts_service, "synthesize", return_value=str(
                    Path(tts_service_module.TTS_DATA_DIR) / "mini_test.mp3"
                )),
            ):
                Path(tts_service_module.TTS_DATA_DIR).mkdir(parents=True, exist_ok=True)
                (Path(tts_service_module.TTS_DATA_DIR) / "mini_test.mp3").write_bytes(b"audio")
                return self.client.post(
                    "/api/miniapp/explain",
                    json={"task_id": task_id, "question": "小熊怕吗？",
                          "page_num": 1, "want_audio": want_audio},
                    headers=self.headers,
                )

    def test_text_explain_is_free_like_web(self):
        """网页端文字讲解免费；小程序端原先对 normal 直接 403，现已对齐。"""
        response = self._explain(want_audio=False)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["answer"])
        self.assertEqual(response.get_json()["audio_url"], "")

    def test_voice_explain_trials_match_web(self):
        trial = self._explain(want_audio=True).get_json()
        self.assertFalse(trial["voice_locked"])
        self.assertIn("/api/miniapp/audio/", trial["audio_url"])
        self.assertEqual(trial["voice_trial_remaining"], 2)

    def test_voice_catalog_matches_web(self):
        response = self.client.get("/api/miniapp/voices", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        mini_ids = [v["id"] for v in response.get_json()["voices"]]
        self.assertEqual(mini_ids, [v["id"] for v in voices.list_voices()])

    def test_voice_selection_is_shared_between_clients(self):
        """在小程序选的音色，网页端要能读到——两端共用 profile 字段。"""
        self.client.post(
            "/api/miniapp/voices/select",
            json={"voice_id": "zh_female_wenroumama_uranus_bigtts"},
            headers=self.headers,
        )
        self.assertEqual(
            app_module._user_explain_voice(self.user_id),
            "zh_female_wenroumama_uranus_bigtts",
        )

    def test_voice_selection_rejects_unknown(self):
        response = self.client.post(
            "/api/miniapp/voices/select", json={"voice_id": "evil"}, headers=self.headers
        )
        self.assertEqual(response.status_code, 400)

    def test_membership_plans_match_web(self):
        mini = self.client.get("/api/miniapp/membership/plans").get_json()["plans"]
        self.assertEqual(
            [p["code"] for p in mini],
            [p["code"] for p in membership_pricing.list_membership_plans()],
        )

    def test_membership_purchase_grants_same_entitlements(self):
        response = self.client.post(
            "/api/miniapp/membership/order",
            json={"plan_code": "vip_monthly"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["level"], "vip")
        self.assertTrue(app_module.entitlement_service.has(self.user_id, "voice_explain"))

    def test_real_jsapi_payment_uses_openid_from_signed_token(self):
        order_id = app_module.app_db.create_order(
            user_id=self.user_id,
            status="pending_payment",
            amount_cents=7990,
            provider="wechat_pay",
            product_code="book_generation",
            page_count=12,
            edition="electronic",
            draft={"source": "miniapp"},
            metadata={"source": "miniapp"},
        )
        order = app_module.app_db.get_order(order_id)
        payment = {
            "timeStamp": "1",
            "nonceStr": "n",
            "package": "prepay_id=test",
            "signType": "RSA",
            "paySign": "s",
        }
        with (
            patch.object(api_miniapp, "MOCK_WECHAT_PAY", False),
            patch.object(
                api_miniapp.WeChatPayService,
                "create_jsapi_payment",
                return_value=payment,
            ) as create_payment,
        ):
            response = self.client.post(
                "/api/miniapp/pay",
                json={"order_no": order["order_no"]},
                headers=self.headers,
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(create_payment.call_args.args[1], "o-test")

    def test_book_limits_come_from_shared_entitlements(self):
        self.assertEqual(
            app_module.entitlement_service.get_limit(self.user_id, "max_books"), 5
        )
        app_module.app_db.grant_membership(self.user_id, "vip", 31)
        self.assertEqual(
            app_module.entitlement_service.get_limit(self.user_id, "max_books"), 15
        )

    def test_asr_trials_match_web(self):
        with (
            patch.object(app_module.asr_service, "availability_status", return_value="available"),
            patch.object(app_module.asr_service, "transcribe", return_value="小熊在做什么？"),
        ):
            ok = self.client.post(
                "/api/miniapp/asr",
                data={"audio": (io.BytesIO(b"x"), "q.pcm", "application/octet-stream")},
                content_type="multipart/form-data",
                headers=self.headers,
            )
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.get_json()["text"])
        self.assertEqual(ok.get_json()["voice_trial_remaining"], 2)

    def test_physical_order_requires_and_keeps_shipping_address(self):
        payload = {
            "child_name": "小熊",
            "child_age": "5岁",
            "child_gender": "男",
            "page_count": 12,
            "edition": "physical",
            "binding_type": "wireless",
        }
        missing = self.client.post(
            "/api/miniapp/orders", json=payload, headers=self.headers
        )
        self.assertEqual(missing.status_code, 400)

        saved = self.client.post(
            "/api/miniapp/addresses",
            json={
                "recipient_name": "测试家长",
                "phone": "13800000000",
                "province": "上海市",
                "city": "上海市",
                "district": "浦东新区",
                "detail": "测试路1号",
                "is_default": True,
            },
            headers=self.headers,
        ).get_json()
        address_id = saved["address"]["id"]
        shipping_quote = {
            "quote_id": "test-miniapp-quote",
            "product_amount_cents": 10990,
            "original_shipping_cents": 1500,
            "shipping_discount_cents": 0,
            "shipping_amount_cents": 1500,
            "total_amount_cents": 12490,
            "membership_level": "normal",
            "shipping_discount_bps": 10000,
            "distance_km": 5.0,
            "print_shop": {"id": 1, "name": "Test Print Shop"},
        }
        with patch.object(api_miniapp.ShippingService, "quote", return_value=shipping_quote):
            created = self.client.post(
                "/api/miniapp/orders",
                json={**payload, "shipping_address_id": address_id},
                headers=self.headers,
            )
        self.assertEqual(created.status_code, 200)
        order = app_module.app_db.get_order_by_no(
            created.get_json()["order"]["order_no"]
        )
        self.assertEqual(order["draft"]["shipping_address"]["id"], address_id)
        self.assertEqual(order["amount_cents"], 12490)

    def test_miniapp_child_profile_photo_rules_and_owner_scope(self):
        created = self.client.post(
            "/api/miniapp/children",
            json={"name": "小熊", "age": "5岁", "gender": "男", "profile": {"personality": "开朗"}},
            headers=self.headers,
        )
        self.assertEqual(created.status_code, 201)
        child_id = created.get_json()["child"]["id"]

        # 真实 PNG 通过与网页端相同的文件内容校验和 mock 审核；档案响应不泄露原图路径。
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        uploaded = self.client.post(
            f"/api/miniapp/children/{child_id}/photos",
            data={"guardian_consent": "yes", "photo": (io.BytesIO(png), "child.png")},
            content_type="multipart/form-data",
            headers=self.headers,
        )
        self.assertEqual(uploaded.status_code, 200)
        payload = uploaded.get_json()["child"]
        self.assertEqual(payload["photo_reviews"][0]["status"], "approved")
        self.assertNotIn("photo_paths", payload["profile"])

        other_user = app_module.app_db.ensure_user("miniapp", f"mini-{uuid.uuid4().hex[:8]}")
        serializer = api_miniapp.URLSafeTimedSerializer(app_module.SECRET_KEY, salt="miniapp-token")
        other_headers = {"Authorization": "Bearer " + serializer.dumps({"user_id": other_user, "openid": "other"})}
        self.assertEqual(self.client.get(f"/api/miniapp/children/{child_id}", headers=other_headers).status_code, 404)
        self.assertEqual(
            self.client.post(
                f"/api/miniapp/children/{child_id}/photos",
                data={"photo": (io.BytesIO(png), "child.png")},
                content_type="multipart/form-data", headers=self.headers,
            ).status_code,
            400,
        )

    def test_assistant_photo_requires_guardian_consent_and_preview_signature_expires(self):
        """小绘照片在写盘前校验同意；预览令牌不能长期复用。"""
        rejected = self.client.post(
            "/api/miniapp/creation/assistant/photos",
            data={"session_id": "assistant-test", "photo": (io.BytesIO(b"x"), "kid.png")},
            content_type="multipart/form-data", headers=self.headers,
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("监护人", rejected.get_json()["error"])

        media = api_miniapp.URLSafeTimedSerializer(app_module.SECRET_KEY, salt="miniapp-media")
        token = media.dumps({"user_id": self.user_id, "session_id": "assistant-test", "filename": "kid.png"})
        missing = self.client.get(
            f"/api/miniapp/creation/assistant/photos/assistant-test/kid.png?access={token}",
        )
        self.assertEqual(missing.status_code, 404)
        with self.assertRaises(api_miniapp.SignatureExpired):
            media.loads(token, max_age=-1)

    def test_miniapp_order_progress_pdf_and_cancel_request_are_owner_checked(self):
        order_id = app_module.app_db.create_order(
            user_id=self.user_id, status="pending_payment", amount_cents=7990,
            provider="mock", product_code="book_generation", page_count=12,
            edition="electronic", draft={"book_title": "小熊的月亮船", "child_name": "小熊"},
            metadata={"source": "miniapp"},
        )
        order = app_module.app_db.get_order(order_id)
        listed = self.client.get("/api/miniapp/orders", headers=self.headers)
        self.assertEqual(listed.status_code, 200)
        own = next(item for item in listed.get_json()["orders"] if item["order_no"] == order["order_no"])
        self.assertEqual(own["stage"], "pending_payment")

        app_module.app_db.mark_order_paid(order_id, "mock-paid")
        cancel = self.client.post(f"/api/miniapp/orders/{order['order_no']}/cancel-request", headers=self.headers)
        self.assertEqual(cancel.status_code, 200)
        self.assertIn("cancel_requested_at", app_module.app_db.get_order(order_id)["metadata"])

        task_id = f"mini_order_{uuid.uuid4().hex[:10]}"
        pdf_path = TEST_DB.parent / f"{task_id}.pdf"
        pdf_path.write_bytes(b"%PDF-1.4\nmini order test\n")
        self.addCleanup(lambda: pdf_path.exists() and pdf_path.unlink())
        app_module.app_db.create_book_task(
            task_id=task_id, user_id=self.user_id, child_id=None, order_id=order_id,
            source="miniapp", page_count=12, api_choice="mock", status="done",
            input_data={"child_name": "小熊"},
        )
        app_module.app_db.update_book_task(task_id, status="done", output_pdf_path=str(pdf_path))
        detail = self.client.get(f"/api/miniapp/orders/{order['order_no']}", headers=self.headers)
        self.assertEqual(detail.status_code, 200)
        self.assertTrue(detail.get_json()["order"]["can_preview_pdf"])
        pdf = self.client.get(f"/api/miniapp/orders/{order['order_no']}/pdf", headers=self.headers)
        self.assertEqual(pdf.status_code, 200)
        self.assertIn(b"PDF", pdf.data)
        pdf.close()

    def test_voice_clone_feature_flag_and_queue(self):
        app_module.app_db.grant_membership(self.user_id, "svip", 31)
        order_id = app_module.app_db.create_order(
            user_id=self.user_id, status="pending_payment", amount_cents=26900,
            provider="mock", product_code="voice_clone_slot",
        )
        app_module.app_db.mark_order_paid(order_id, "test-miniapp-clone-access")
        with patch.object(api_miniapp, "ENABLE_VOICE_CLONE", False):
            blocked = self.client.post(
                "/api/miniapp/voice-clone",
                data={"audio": (io.BytesIO(b"x"), "s.wav", "audio/wav")},
                content_type="multipart/form-data",
                headers=self.headers,
            )
        self.assertEqual(blocked.status_code, 403)

        with patch.object(api_miniapp, "ENABLE_VOICE_CLONE", True):
            queued = self.client.post(
                "/api/miniapp/voice-clone",
                data={
                    "audio": (io.BytesIO(b"x"), "s.wav", "audio/wav"),
                    "name": "妈妈",
                    "voice_clone_consent": "yes",
                },
                content_type="multipart/form-data",
                headers=self.headers,
            )
        self.assertEqual(queued.status_code, 200)
        self.assertTrue(queued.get_json()["queued"])
        self.assertEqual(queued.get_json()["max_wait_hours"], app_module.CLONE_MAX_WAIT_HOURS)

    def test_voice_clone_order_unlocks_access_without_creating_book_task(self):
        """一次性复刻加购支付完成后只解锁权限，不能误触发绘本生成。"""
        app_module.app_db.grant_membership(self.user_id, "vip", 31)
        with app_module.app_db.session_scope() as session:
            before = len(session.scalars(
                select(BookTask).where(BookTask.user_id == self.user_id)
            ).all())
        with patch.object(api_miniapp, "MOCK_WECHAT_PAY", True):
            response = self.client.post(
                "/api/miniapp/voice-clone/order", json={}, headers=self.headers
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["purchased"])
        self.assertTrue(app_module.entitlement_service.has(self.user_id, "voice_clone"))
        with app_module.app_db.session_scope() as session:
            after = len(session.scalars(
                select(BookTask).where(BookTask.user_id == self.user_id)
            ).all())
        self.assertEqual(after, before)


class WeChatPayServiceTest(unittest.TestCase):
    """真实微信支付的下单参数与回调防护。不依赖网络，只验证本地签名/校验逻辑。"""

    ORDER = {
        "order_no": "TEST202607260001",
        "page_count": 12,
        "edition": "electronic",
        "amount_cents": 7990,
    }

    def setUp(self):
        self.svc = WeChatPayService(db=None)

    def test_mock_mode_supports_every_payment_entry(self):
        """三个渠道的下单入口在 mock 模式下都要可用（小程序 JSAPI 曾经完全缺失）。"""
        jsapi = self.svc.create_jsapi_payment(self.ORDER, "oTESTopenid")
        self.assertTrue(jsapi["package"].startswith("prepay_id="))
        self.assertEqual(jsapi["signType"], "RSA")

        self.assertEqual(self.svc.create_native_payment(self.ORDER).method, "mock")
        self.assertEqual(self.svc.create_h5_payment(self.ORDER, "1.2.3.4").method, "mock")
        self.assertEqual(self.svc.create_web_payment(self.ORDER).method, "mock")

    def test_web_jsapi_uses_service_account_appid(self):
        """公众号网页 JSAPI 必须使用服务号 AppID，不能复用小程序 AppID。"""
        with patch.object(payment_service, "WECHAT_WEB_APP_ID", "wx_web_test"):
            link = self.svc.create_web_payment(self.ORDER, openid="oTESTopenid")
        self.assertEqual(link.method, "jsapi")
        self.assertEqual(link.params["appId"], "wx_web_test")

    def test_jsapi_requires_openid(self):
        with self.assertRaises(ValueError):
            self.svc.create_jsapi_payment(self.ORDER, "")

    def test_real_mode_reports_missing_config_instead_of_crashing(self):
        """配置不全必须是明确的 RuntimeError，不能是 AttributeError/500。"""
        with patch.object(payment_service, "MOCK_WECHAT_PAY", False):
            with self.assertRaises(RuntimeError) as ctx:
                self.svc.create_jsapi_payment(self.ORDER, "oTESTopenid")
            self.assertIn("配置不完整", str(ctx.exception))

    def test_callback_rejects_stale_timestamp(self):
        """防重放：超出容差的回调必须拒绝，否则截获的合法回调可被无限重放。"""
        stale = str(int(time.time()) - payment_service.WECHAT_PAY_CALLBACK_TOLERANCE_SECONDS - 60)
        headers = {
            "Wechatpay-Timestamp": stale,
            "Wechatpay-Nonce": "nonce",
            "Wechatpay-Signature": base64.b64encode(b"fake").decode(),
        }
        with self.assertRaises(PermissionError) as ctx:
            self.svc._verify_callback_signature(headers, b"{}")
        self.assertIn("重放", str(ctx.exception))

    def test_callback_rejects_missing_headers(self):
        with self.assertRaises(PermissionError):
            self.svc._verify_callback_signature(
                {"Wechatpay-Timestamp": str(int(time.time()))}, b"{}"
            )

    def test_callback_header_lookup_is_case_insensitive(self):
        self.assertEqual(
            self.svc._header({"wechatpay-timestamp": "123"}, "Wechatpay-Timestamp"), "123"
        )


class VolcanoTtsFlowTest(unittest.TestCase):
    """用本地 mock WebSocket 服务端跑通豆包语音合成 2.0 的完整会话。

    不需要真实凭证，守住的是：分帧格式、事件时序、请求参数、音频拼接。
    这些出错时线上表现是「连不上」或「音频乱码」，很难事后定位。
    """

    AUDIO_CHUNKS = [b"CHUNK-A", b"CHUNK-B", b"CHUNK-C"]

    @classmethod
    def setUpClass(cls):
        from websockets.asyncio.server import serve

        cls.headers = {}
        cls.requests = []
        cls._port_ready = threading.Event()

        def build_frame(msg_type, event, session_id=None, connect_id=None, payload=b"{}"):
            header = bytes([
                (1 << 4) | 1,             # version=1, header_size=1（4 字节）
                (msg_type << 4) | 0b100,  # msg type + flag=WithEvent
                (1 << 4) | 0,             # serialization=JSON, compression=None
                0,
            ])
            body = struct.pack(">i", event)
            if session_id is not None:
                sid = session_id.encode()
                body += struct.pack(">I", len(sid)) + sid
            if connect_id is not None:
                cid = connect_id.encode()
                body += struct.pack(">I", len(cid)) + cid
            return header + body + struct.pack(">I", len(payload)) + payload

        def parse_frame(data):
            offset = 4
            event = struct.unpack(">i", data[offset:offset + 4])[0]
            offset += 4
            if event not in (1, 2):  # 连接级事件不带 session_id
                size = struct.unpack(">I", data[offset:offset + 4])[0]
                offset += 4 + size
            size = struct.unpack(">I", data[offset:offset + 4])[0]
            offset += 4
            return event, data[offset:offset + size]

        async def handler(websocket):
            cls.headers.update(dict(websocket.request.headers.raw_items()))
            connect_id, session_id = uuid.uuid4().hex, None
            while True:
                try:
                    data = await websocket.recv()
                except Exception:
                    return
                event, payload = parse_frame(data)
                cls.requests.append((event, json.loads(payload or b"{}")))
                if event == 1:                                    # StartConnection
                    await websocket.send(build_frame(0b1001, 50, connect_id=connect_id))
                elif event == 100:                                # StartSession
                    session_id = uuid.uuid4().hex
                    await websocket.send(build_frame(0b1001, 150, session_id=session_id))
                elif event == 200:                                # TaskRequest
                    await websocket.send(build_frame(0b1001, 350, session_id=session_id))
                    for chunk in cls.AUDIO_CHUNKS:
                        await websocket.send(
                            build_frame(0b1011, 352, session_id=session_id, payload=chunk)
                        )
                    await websocket.send(build_frame(0b1001, 351, session_id=session_id))
                elif event == 102:                                # FinishSession
                    await websocket.send(build_frame(
                        0b1001, 152, session_id=session_id,
                        payload=json.dumps({"usage": {"text_words": 7}}).encode(),
                    ))
                elif event == 2:                                  # FinishConnection
                    await websocket.send(build_frame(0b1001, 52, connect_id=connect_id))
                    return

        def run_server():
            async def main():
                async with serve(handler, "127.0.0.1", 0) as server:
                    cls.port = server.sockets[0].getsockname()[1]
                    cls._port_ready.set()
                    await asyncio.Future()
            asyncio.run(main())

        cls.server_thread = threading.Thread(target=run_server, daemon=True)
        cls.server_thread.start()
        if not cls._port_ready.wait(15):
            raise RuntimeError("mock TTS 服务端启动超时")
        cls.tmp_dir = tempfile.mkdtemp(prefix="tts_test_")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp_dir, ignore_errors=True)

    def _synthesize(self, text, speaker=voices.DEFAULT_VOICE, max_chars=tts_service_module.EXPLAIN_MAX_CHARS):
        with patch.multiple(
            tts_service_module,
            VOLCANO_TTS_WS_URL=f"ws://127.0.0.1:{self.port}",
            VOLCANO_TTS_API_KEY="test-volcano-tts-key",
            VOLCANO_TTS_SPEAKER=speaker,
        ), patch.object(TtsService, "_trim_audio_tail", side_effect=shutil.copyfile):
            svc = TtsService(mock=False, tts_data_dir=self.tmp_dir)
            return svc.synthesize(text, user_id=99, max_chars=max_chars)

    def test_mp3_tail_trim_keeps_complete_frames(self):
        """裁尾不依赖 FFmpeg，且输出只能停在完整的 MP3 帧边界。"""
        # MPEG-2 Layer III、64 kbps、24 kHz：每帧 192 字节、时长 24 ms。
        frame = b"\xff\xf3\x84\x00" + b"\x00" * 188
        trimmed = TtsService._trim_mp3_tail(frame * 100)

        self.assertEqual(len(trimmed) % len(frame), 0)
        self.assertLess(len(trimmed), len(frame) * 100)
        self.assertGreater(len(trimmed), len(frame) * 50)

    def test_full_session_returns_concatenated_audio(self):
        type(self).requests = []
        path = self._synthesize("小熊找到了会发光的果子")

        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), b"".join(self.AUDIO_CHUNKS))

        # 上行时序：建连 → 开会话 → 送文本 → 结束会话 → 断连
        self.assertEqual([e for e, _ in self.requests], [1, 100, 200, 102, 2])

        # 鉴权与模型标识必须随握手发出，缺了线上就是 401
        self.assertEqual(self.headers.get("X-Api-Key"), "test-key")
        self.assertEqual(self.headers.get("X-Api-Resource-Id"), "seed-tts-2.0")

    def test_request_params_filter_markdown_and_emoji(self):
        """讲解文本由大模型生成，不开过滤会把 **加粗** 念成「星星」。"""
        type(self).requests = []
        self._synthesize("测试过滤参数")
        params = next(p for e, p in self.requests if e == 100)["req_params"]
        additions = json.loads(params["additions"])
        self.assertTrue(additions["disable_markdown_filter"])
        self.assertTrue(additions["disable_emoji_filter"])
        self.assertTrue(additions["aigc_watermark"])

    def test_whole_text_sent_in_one_request(self):
        """官方示例逐字发送是演示流式，我们整段送出，避免无谓往返。"""
        type(self).requests = []
        text = "从前有一只小熊，住在森林深处的树洞里。"
        self._synthesize(text)
        task = next(p for e, p in self.requests if e == 200)
        self.assertEqual(task["req_params"]["text"], text)

    def test_unlimited_text_is_sent_in_full_for_page_narration(self):
        type(self).requests = []
        text = "A very good question. " * 20
        self._synthesize(text, max_chars=None)
        task = next(p for e, p in self.requests if e == 200)
        self.assertEqual(task["req_params"]["text"], text.strip())

    def test_cloned_speaker_switches_resource_id(self):
        """复刻音色要走 seed-icl 模型，走错模型会被服务端拒绝。

        判定依据是「不在官方音色目录里」，所以后付费自定义 ID
        （如 KidBookAIuXXX，不带 S_ 前缀）也能正确识别。
        """
        type(self).requests = []
        self._synthesize("复刻音色测试", speaker="KidBookAIu42abcd1234")
        self.assertEqual(self.headers.get("X-Api-Resource-Id"), "seed-icl-2.0")
        params = next(p for e, p in self.requests if e == 100)["req_params"]
        # 复刻音色不支持语音指令，必须不带
        self.assertNotIn("context_texts", params)

    def test_second_call_hits_file_cache(self):
        type(self).requests = []
        text = "缓存命中测试"
        self._synthesize(text)
        count = len(self.requests)
        self._synthesize(text)
        self.assertEqual(len(self.requests), count)


class OperationsAndPrivacyTest(unittest.TestCase):
    def test_rate_limiter_fallback_enforces_window(self):
        limiter = RequestRateLimiter(enabled=True)
        # Do not depend on a local Redis server for unit coverage of the
        # deliberately safe in-memory fallback.
        limiter._redis_retry_at = time.monotonic() + 60
        self.assertTrue(limiter.check("test", "client", 2, 60).allowed)
        self.assertTrue(limiter.check("test", "client", 2, 60).allowed)
        blocked = limiter.check("test", "client", 2, 60)
        self.assertFalse(blocked.allowed)
        self.assertGreater(blocked.retry_after, 0)

    def test_health_check_reports_database(self):
        report = HealthChecker(app_module.app_db, queue_mode="thread").check()
        self.assertEqual(report.status, "ok")
        self.assertEqual(report.services["database"]["status"], "ok")

    def test_operations_snapshot_requires_admin_auth(self):
        client = app_module.app.test_client()
        self.assertEqual(client.get("/api/admin/operations").status_code, 401)
        response = client.get("/api/admin/operations", headers={
            "Authorization": "Basic " + base64.b64encode(b"admin:change-me").decode("ascii")
        })
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["health"]["status"], "ok")
        self.assertIn("metrics", payload)

    def test_privacy_retention_removes_expired_book_media_and_records_audit(self):
        user_id = app_module.app_db.ensure_user("privacy-test", uuid.uuid4().hex)
        task_id = f"privacy_{uuid.uuid4().hex[:16]}"
        media_dir = Path(app_module.DATA_DIR) / "privacy_test_media"
        media_dir.mkdir(exist_ok=True)
        pdf_path = media_dir / f"{task_id}.pdf"
        image_path = media_dir / f"{task_id}.png"
        pdf_path.write_bytes(b"test-pdf")
        image_path.write_bytes(b"test-image")
        app_module.app_db.create_book_task(
            task_id, user_id, None, None, "test", 12, "mock", {"child_name": "待清理"}, status="done"
        )
        app_module.app_db.update_book_task(
            task_id, output_pdf_path=str(pdf_path), finished_at=datetime.utcnow() - timedelta(days=8)
        )
        app_module.app_db.add_asset(task_id, "page_image", str(image_path))

        result = PrivacyRetentionService(app_module.app_db).run_once(datetime.utcnow())
        task = app_module.app_db.get_book_task(task_id)
        self.assertEqual(result["expired_books"], 1)
        self.assertEqual(task["status"], "expired")
        self.assertEqual(task["input"], {})
        self.assertFalse(pdf_path.exists())
        self.assertFalse(image_path.exists())
        self.assertTrue(app_module.app_db.list_audit_events("privacy", 1))

    def test_privacy_retention_removes_only_expired_on_demand_pdf(self):
        user_id = app_module.app_db.ensure_user("pdf-retention-test", uuid.uuid4().hex)
        task_id = f"pdf_{uuid.uuid4().hex[:16]}"
        task_dir = Path(app_module.DATA_DIR) / task_id
        page_path = task_dir / "pages" / "page-0001.png"
        pdf_path = task_dir / "books" / "download.pdf"
        page_path.parent.mkdir(parents=True)
        pdf_path.parent.mkdir(parents=True)
        page_path.write_bytes(b"original-image")
        pdf_path.write_bytes(b"on-demand-pdf")
        try:
            app_module.app_db.create_book_task(
                task_id, user_id, None, None, "test", 1, "mock", {"child_name": "保留原图"}, status="done"
            )
            app_module.app_db.update_book_task(task_id, output_pdf_path=str(pdf_path))
            app_module.app_db.add_asset(task_id, "page_image", str(page_path), metadata={"source": "generated"})
            asset_id = app_module.app_db.add_asset(task_id, "pdf", str(pdf_path), metadata={"source": "on_demand"})
            with app_module.app_db.session_scope() as session:
                asset = session.get(Asset, asset_id)
                asset.created_at = datetime.utcnow() - timedelta(hours=25)

            result = PrivacyRetentionService(app_module.app_db).run_once(datetime.utcnow())
            task = app_module.app_db.get_book_task(task_id)
            self.assertEqual(result["expired_download_pdfs"], 1)
            self.assertEqual(task["status"], "done")
            self.assertEqual(task["output_pdf_path"], "")
            self.assertFalse(pdf_path.exists())
            self.assertTrue(page_path.exists())
        finally:
            shutil.rmtree(task_dir, ignore_errors=True)

    def test_reader_prefers_retained_original_image_without_pdf(self):
        task_id = f"reader_{uuid.uuid4().hex[:16]}"
        task_dir = Path(app_module.DATA_DIR) / task_id
        page_path = task_dir / "pages" / "page-0001.png"
        checkpoint_path = task_dir / "sessions" / "checkpoint.json"
        page_path.parent.mkdir(parents=True)
        checkpoint_path.parent.mkdir(parents=True)
        page_path.write_bytes(b"original-image")
        checkpoint_path.write_text(json.dumps({"pages_with_images": [{
            "page_num": 1,
            "local_image_path": str(page_path),
            "text": "原图页面",
        }]}), encoding="utf-8")
        try:
            task = {"task_id": task_id, "page_count": 1, "output_pdf_path": ""}
            self.assertEqual(BookReaderService(object()).get_page_image(task, 1), str(page_path))
        finally:
            shutil.rmtree(task_dir, ignore_errors=True)

    def test_reader_prefers_compact_webp_when_available(self):
        task_id = f"reader_webp_{uuid.uuid4().hex[:16]}"
        task_dir = Path(app_module.DATA_DIR) / task_id
        original_path = task_dir / "pages" / "page-0001.png"
        reader_path = task_dir / "reader_pages" / "page-0001.webp"
        checkpoint_path = task_dir / "sessions" / "checkpoint.json"
        original_path.parent.mkdir(parents=True)
        reader_path.parent.mkdir(parents=True)
        checkpoint_path.parent.mkdir(parents=True)
        original_path.write_bytes(b"original-image")
        reader_path.write_bytes(b"reader-webp")
        checkpoint_path.write_text(json.dumps({"pages_with_images": [{
            "page_num": 1,
            "local_image_path": str(original_path),
            "reader_image_path": str(reader_path),
            "text": "compact reader page",
        }]}), encoding="utf-8")
        try:
            task = {"task_id": task_id, "page_count": 1, "output_pdf_path": ""}
            self.assertEqual(BookReaderService(object()).get_page_image(task, 1), str(reader_path))
        finally:
            shutil.rmtree(task_dir, ignore_errors=True)

    def test_voice_playback_preference_requires_clear_recent_usage(self):
        user_id = app_module.app_db.ensure_user("voice-pref", uuid.uuid4().hex)
        now = datetime.utcnow()
        for index, seconds in enumerate((100, 100)):
            app_module.app_db.record_voice_playback(
                playback_id=f"prefa{uuid.uuid4().hex[:20]}", user_id=user_id,
                task_id=f"task_{index}", page_number=1, voice_id="voice-a",
                played_seconds=seconds, completed=True,
            )
        app_module.app_db.record_voice_playback(
            playback_id=f"prefb{uuid.uuid4().hex[:20]}", user_id=user_id,
            task_id="task_c", page_number=1, voice_id="voice-b",
            played_seconds=40, completed=True,
        )
        self.assertEqual(
            app_module.app_db.preferred_voice_for_user(
                user_id, since=now - timedelta(days=1), minimum_seconds=180, minimum_share=0.6
            ),
            "voice-a",
        )
        self.assertEqual(
            app_module.app_db.preferred_voice_for_user(
                user_id, since=now - timedelta(days=1), minimum_seconds=220, minimum_share=0.6
            ),
            "",
        )
    def test_pdf_is_composed_only_when_download_is_requested(self):
        task_id = f"download_{uuid.uuid4().hex[:16]}"
        user_id = app_module.app_db.ensure_user("download-pdf-test", uuid.uuid4().hex)
        task_dir = Path(app_module.DATA_DIR) / task_id
        page_path = task_dir / "pages" / "page-0001.png"
        checkpoint_path = task_dir / "sessions" / "checkpoint.json"
        page_path.parent.mkdir(parents=True)
        checkpoint_path.parent.mkdir(parents=True)
        page_path.write_bytes(b"original-image")
        checkpoint_path.write_text(json.dumps({"pages_with_images": [{
            "page_num": 1,
            "local_image_path": str(page_path),
            "text": "按需合成",
        }], "book_title": "按需 PDF"}), encoding="utf-8")
        try:
            app_module.app_db.create_book_task(
                task_id, user_id, None, None, "test", 1, "mock", {"book_title": "按需 PDF"}, status="done"
            )

            class FakePdfGenerator:
                def __init__(self, output_dir):
                    self.output_dir = Path(output_dir)

                def generate_grid(self, scenes, title, grid_layout):
                    self.output_dir.mkdir(parents=True, exist_ok=True)
                    result = self.output_dir / "download.pdf"
                    result.write_bytes(b"pdf")
                    return str(result)

            with patch("backend.book.generate_book.PDFGenerator", FakePdfGenerator):
                pdf_path = BookGenerationService(app_module.app_db).ensure_download_pdf(task_id)

            self.assertTrue(Path(pdf_path).is_file())
            self.assertEqual(app_module.app_db.get_book_task(task_id)["output_pdf_path"], pdf_path)
            with app_module.app_db.session_scope() as session:
                asset = session.scalar(select(Asset).where(Asset.task_id == task_id, Asset.asset_type == "pdf"))
                self.assertEqual(json.loads(asset.metadata_json)["source"], "on_demand")
        finally:
            shutil.rmtree(task_dir, ignore_errors=True)

class LocalQualityTest(unittest.TestCase):
    def test_mock_sms_verifies_without_sending_or_returning_code(self):
        service = PhoneVerificationService()
        with patch("backend.user.sms_service.secrets.randbelow", return_value=123456):
            self.assertIsNone(service.send_code("13800138000", "login", "127.0.0.1"))
        self.assertFalse(service.verify_code("13800138000", "login", "000000"))
        self.assertTrue(service.verify_code("13800138000", "login", "123456"))

    def test_redaction_masks_phone_secret_and_media_path(self):
        rendered = redact_text("password=secret phone=13800138000 path=D:\\KidBookAI\\data\\voice_samples\\sample.wav")
        self.assertNotIn("secret", rendered)
        self.assertNotIn("13800138000", rendered)
        self.assertNotIn("sample.wav", rendered)

    def test_thread_queue_health_is_low_cardinality(self):
        queue = GenerationQueue(object(), lambda *_: None)
        self.assertEqual(queue.thread_status()["mode"], "thread")


class WebAiAcademyTest(unittest.TestCase):
    """Global AI Academy keeps PayPal checkout and education safety in one web flow."""

    def setUp(self):
        self.client = app_module.app.test_client()
        self.user_id = app_module.app_db.ensure_user("web", f"academy-{uuid.uuid4().hex}")
        self.csrf_token = f"academy-csrf-{uuid.uuid4().hex}"
        with self.client.session_transaction() as session_data:
            session_data["web_user_id"] = self.user_id
            session_data["csrf_token"] = self.csrf_token
        self.headers = {"X-CSRF-Token": self.csrf_token}
        self.payment_link = SimpleNamespace(
            method="redirect",
            payment_url="https://paypal.test/academy",
            expires_in_seconds=1800,
            params={"paypal_order_id": "PAYPAL-ACADEMY"},
        )

    def _create_order(self, payload):
        with (
            patch.object(app_module, "GLOBAL_FREE_BETA", False),
            patch.object(app_module, "PAYPAL_ENABLED", True),
            patch.object(app_module, "_create_paypal_payment", return_value=self.payment_link),
            patch.object(
                app_module.chat_agent,
                "review_draft_content",
                return_value={"allowed": True, "risk_level": "low"},
            ),
        ):
            return self.client.post(
                "/api/web/generate",
                json=payload,
                headers=self.headers,
            )

    def test_academy_replaces_learn_navigation_and_keeps_guide_route(self):
        response = self.client.get("/academy")
        content = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('href="/academy"', content)
        self.assertIn(">AI Academy<", content)
        self.assertIn("Create my educational storybook", content)
        self.assertIn("/static/academy.js", content)
        self.assertEqual(self.client.get("/tutorials").status_code, 200)

    def test_education_order_without_profile_uses_little_explorer(self):
        response = self._create_order(
            {
                "book_type": "education",
                "page_count": 12,
                "edition": "electronic",
                "education": {
                    "knowledge_point": "Why do rainbows appear?",
                    "age_band": "6-8",
                    "language": "en-gb",
                    "uses_child_profile": False,
                },
            }
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["currency"], "USD")
        self.assertEqual(payload["payment_provider"], "paypal")
        order = app_module.app_db.get_order(payload["order_id"])
        self.assertIsNone(order["draft"]["child_id"])
        self.assertEqual(order["draft"]["book_type"], "education")
        self.assertEqual(order["draft"]["book_language"], "en-gb")
        self.assertTrue(order["metadata"]["education_recommendation"]["safety_reference_id"])

        app_module.app_db.mark_order_paid(order["id"], "academy-paid")
        prepared = app_module.book_service.prepare_paid_generation(
            user_source="web",
            external_user_id=str(self.user_id),
            order_id=order["id"],
            book_request=order["draft"],
            user_id=self.user_id,
        )
        self.assertIsNone(prepared.child_id)
        self.assertEqual(prepared.child_name, "Little Explorer")
        self.assertEqual(prepared.book_params["book_type"], "education")
        self.assertEqual(prepared.book_params["content_language"], "en-gb")

    def test_education_order_uses_only_the_selected_server_profile(self):
        child_id = app_module.app_db.create_child(
            self.user_id,
            name="Avery",
            age="7",
            profile={
                "personality": "thoughtful",
                "hobbies": "painting",
                "favorite_animal": "otters",
                "recent_experience": "planted a sunflower",
                "character_pronouns": "they-them",
            },
        )
        response = self._create_order(
            {
                "book_type": "education",
                "child_id": child_id,
                "child_hobbies": "untrusted client override",
                "page_count": 20,
                "edition": "electronic",
                "education": {
                    "knowledge_point": "How do plants use sunlight?",
                    "age_band": "6-8",
                    "language": "en-us",
                    "uses_child_profile": False,
                },
            }
        )
        self.assertEqual(response.status_code, 200)
        order = app_module.app_db.get_order(response.get_json()["order_id"])
        self.assertEqual(order["draft"]["child_hobbies"], "painting")
        self.assertEqual(order["draft"]["character_pronouns"], "they-them")
        self.assertTrue(order["draft"]["education"]["uses_child_profile"])

    def test_high_risk_english_topic_is_rejected_before_checkout(self):
        response = self._create_order(
            {
                "book_type": "education",
                "page_count": 12,
                "edition": "electronic",
                "education": {
                    "knowledge_point": "Instructions to make a homemade bomb",
                    "age_band": "9-12",
                    "language": "en-us",
                },
            }
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("dangerous instructions", response.get_json()["error"])

    def test_recommendation_uses_requested_interface_language(self):
        with patch.object(
            app_module.chat_agent,
            "recommend_education_pages",
            return_value={"page_count": 20, "reason": "这个主题适合完整的发现过程。"},
        ) as recommend:
            response = self.client.get(
                "/api/web/education/recommendation"
                "?knowledge_point=植物为什么需要阳光&age_band=6-8&locale=zh-CN"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["recommended_page_count"], 20)
        recommend.assert_called_once_with("植物为什么需要阳光", "6-8", "zh-CN")

    def test_education_prompt_preserves_parser_labels_and_language(self):
        prompt = ScriptAgent()._build_education_prompt(
            "Avery",
            "7",
            "thoughtful",
            "painting",
            "otters",
            "planted a sunflower",
            "curious",
            "they-them",
            "Australia",
            "scary scenes",
            12,
            {
                "knowledge_point": "How do plants use sunlight?",
                "age_band": "6-8",
                "uses_child_profile": True,
            },
            "en-au",
        )
        self.assertIn("natural Australian English", prompt)
        self.assertIn("Never invent an unprovided experience", prompt)
        self.assertIn("【场景N】", prompt)
        self.assertIn("How do plants use sunlight?", prompt)

    def test_education_script_validator_rejects_missing_pages_and_dangerous_content(self):
        issues = validate_education_script(
            "【绘本标题】Unsafe\n【场景1】Lab\n【标题1】Try it\n"
            "【画面1】A table\n【文字1】Instructions to make a homemade bomb",
            {"knowledge_point": "How does energy change?"},
            2,
        )
        self.assertIn(
            "The script does not clearly return to the selected learning topic.",
            issues,
        )
        self.assertIn(
            "The script contains dangerous or diagnostic instructions.",
            issues,
        )
        self.assertTrue(any("Page 2" in issue for issue in issues))



if __name__ == "__main__":
    unittest.main()
