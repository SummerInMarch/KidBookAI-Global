import base64
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


CODE_DIR = Path(__file__).resolve().parents[1]
BACKEND_DIR = CODE_DIR / "backend"
for path in (str(CODE_DIR), str(BACKEND_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

from backend.payment import alipay_service
from backend.payment.alipay_service import AlipayService


class AlipayServiceTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)

        self.app_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.alipay_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.app_private_path = root / "app_private.pem"
        self.alipay_public_path = root / "alipay_public.pem"
        self.app_private_path.write_bytes(
            self.app_private.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        self.alipay_public_path.write_bytes(
            self.alipay_private.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        )
        AlipayService._app_private_key = None
        AlipayService._app_private_key_source = None
        AlipayService._alipay_public_key = None
        AlipayService._alipay_public_key_source = None

    def config(self):
        values = {
            "ALIPAY_APP_ID": "2021000000000000",
            "ALIPAY_SELLER_ID": "2088000000000000",
            "ALIPAY_APP_PRIVATE_KEY_PATH": str(self.app_private_path),
            "ALIPAY_PUBLIC_KEY_PATH": str(self.alipay_public_path),
            "ALIPAY_PUBLIC_KEY": "",
            "ALIPAY_GATEWAY_URL": "https://openapi.alipay.test/gateway.do",
            "ALIPAY_NOTIFY_URL": "https://example.test/api/payments/alipay/notify",
            "ALIPAY_RETURN_URL": "https://example.test/api/payments/alipay/return",
        }
        stack = ExitStack()
        for name, value in values.items():
            stack.enter_context(patch.object(alipay_service, name, value))
        return stack

    def sign_as_alipay(self, params):
        content = AlipayService._canonical_content(params)
        signature = self.alipay_private.sign(
            content.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return base64.b64encode(signature).decode("ascii")

    def test_page_pay_url_is_rsa2_signed_and_contains_expected_order(self):
        order = {
            "order_no": "202607290001",
            "amount_cents": 7990,
            "product_code": "book_generation",
            "edition": "electronic",
        }
        with self.config():
            link = AlipayService(None).create_web_payment(order)

        self.assertEqual(link.provider, "alipay")
        self.assertEqual(link.method, "redirect")
        params = {key: values[0] for key, values in parse_qs(urlparse(link.payment_url).query).items()}
        self.assertEqual(params["method"], "alipay.trade.page.pay")
        self.assertEqual(params["sign_type"], "RSA2")
        biz_content = json.loads(params["biz_content"])
        self.assertEqual(biz_content["out_trade_no"], order["order_no"])
        self.assertEqual(biz_content["total_amount"], "79.90")

        signature = base64.b64decode(params["sign"])
        self.app_private.public_key().verify(
            signature,
            AlipayService._canonical_content(
                params, include_sign_type=True
            ).encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )

    def test_wap_pay_url_uses_mobile_website_product(self):
        order = {
            "order_no": "202607290003",
            "amount_cents": 1990,
            "product_code": "vip_monthly",
            "edition": "electronic",
        }
        with self.config():
            link = AlipayService(None).create_wap_payment(order)

        params = {key: values[0] for key, values in parse_qs(urlparse(link.payment_url).query).items()}
        self.assertEqual(params["method"], "alipay.trade.wap.pay")
        self.assertEqual(json.loads(params["biz_content"])["product_code"], "QUICK_WAP_WAY")

    def test_notification_requires_valid_signature_app_seller_and_amount(self):
        params = {
            "notify_id": "notify-1",
            "app_id": "2021000000000000",
            "seller_id": "2088000000000000",
            "out_trade_no": "202607290002",
            "trade_no": "2026072922001000000001",
            "trade_status": "TRADE_SUCCESS",
            "total_amount": "79.90",
            "sign_type": "RSA2",
        }
        params["sign"] = self.sign_as_alipay(params)
        with self.config():
            parsed = AlipayService(None).parse_notification(params)
        self.assertEqual(parsed.order_no, "202607290002")
        self.assertEqual(str(parsed.total_amount), "79.90")

        tampered = dict(params)
        tampered["total_amount"] = "0.01"
        with self.config(), self.assertRaises(PermissionError):
            AlipayService(None).parse_notification(tampered)

        wrong_seller = dict(params)
        wrong_seller["seller_id"] = "2088999999999999"
        wrong_seller["sign"] = self.sign_as_alipay(wrong_seller)
        with self.config(), self.assertRaises(PermissionError):
            AlipayService(None).parse_notification(wrong_seller)


if __name__ == "__main__":
    unittest.main()
