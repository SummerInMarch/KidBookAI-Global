import os
import unittest
from unittest.mock import patch

os.environ.setdefault("DATABASE_MODE", "legacy")
os.environ.setdefault("PAYPAL_ENABLED", "false")

from backend.payment import get_book_price
from backend.payment.paypal_service import PayPalService
from backend.payment import paypal_service


class _Response:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class UsdPricingTest(unittest.TestCase):
    def test_public_usd_book_prices(self):
        self.assertEqual(get_book_price(12).amount_cents, 10)
        self.assertEqual(get_book_price(20).amount_cents, 10)
        self.assertEqual(get_book_price(32).amount_cents, 10)
        self.assertEqual(get_book_price(40).amount_cents, 10)
        for page_count in (20, 32, 40):
            with self.assertRaises(ValueError):
                get_book_price(page_count, "physical", "wireless")


class PayPalCheckoutTest(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch.object(paypal_service, "PAYPAL_ENABLED", True),
            patch.object(paypal_service, "PAYPAL_CLIENT_ID", "test-client"),
            patch.object(paypal_service, "PAYPAL_CLIENT_SECRET", "test-secret"),
            patch.object(paypal_service, "PAYPAL_WEBHOOK_ID", "WH-TEST"),
            patch.object(paypal_service, "PAYPAL_API_BASE", "https://paypal.test"),
            patch.object(paypal_service, "PAYPAL_RETURN_URL", "https://truemiwa.xyz/api/payments/paypal/return"),
            patch.object(paypal_service, "PAYPAL_CANCEL_URL", "https://truemiwa.xyz/api/payments/paypal/cancel"),
        ]
        for item in self.patches:
            item.start()
        self.addCleanup(lambda: [item.stop() for item in reversed(self.patches)])

    def test_creates_usd_checkout_order_with_server_amount(self):
        service = PayPalService()
        order = {"order_no": "TM-100", "currency": "USD", "amount_cents": 599, "edition": "electronic", "page_count": 32}
        responses = [
            _Response({"access_token": "token"}),
            _Response({"id": "PAYPAL-ORDER-1", "links": [{"rel": "approve", "href": "https://paypal.test/approve"}]}),
        ]
        with patch.object(paypal_service.requests, "post", side_effect=responses) as post:
            link = service.create_checkout_order(order)
        self.assertEqual(link.payment_url, "https://paypal.test/approve")
        self.assertEqual(link.params["paypal_order_id"], "PAYPAL-ORDER-1")
        body = post.call_args_list[1].kwargs["json"]
        self.assertEqual(body["purchase_units"][0]["amount"], {"currency_code": "USD", "value": "5.99"})
        self.assertEqual(body["purchase_units"][0]["custom_id"], "TM-100")

    def test_rejects_non_usd_checkout_order(self):
        with self.assertRaises(ValueError):
            PayPalService().create_checkout_order({"order_no": "TM-101", "currency": "CNY", "amount_cents": 599})

    def test_captures_approved_checkout_order(self):
        service = PayPalService()
        responses = [
            _Response({"access_token": "token"}),
            _Response({"access_token": "token"}),
            _Response({"id": "PAYPAL-ORDER-2", "status": "COMPLETED"}),
        ]
        with patch.object(paypal_service.requests, "post", side_effect=responses) as post, patch.object(
            paypal_service.requests, "get", return_value=_Response({"id": "PAYPAL-ORDER-2", "status": "APPROVED"})
        ) as get:
            result = service.capture_checkout_order("PAYPAL-ORDER-2")
        self.assertEqual(result["status"], "COMPLETED")
        self.assertTrue(get.called)
        self.assertEqual(post.call_args_list[2].args[0], "https://paypal.test/v2/checkout/orders/PAYPAL-ORDER-2/capture")
    def test_verifies_webhook_before_returning_event(self):
        event = {"id": "WH-EVENT-1", "event_type": "PAYMENT.CAPTURE.COMPLETED", "resource": {"id": "CAP-1"}}
        headers = {
            "PAYPAL-AUTH-ALGO": "SHA256withRSA",
            "PAYPAL-CERT-URL": "https://api.paypal.test/cert",
            "PAYPAL-TRANSMISSION-ID": "tx-1",
            "PAYPAL-TRANSMISSION-SIG": "signature",
            "PAYPAL-TRANSMISSION-TIME": "2026-09-07T00:00:00Z",
        }
        service = PayPalService()
        with patch.object(service, "_access_token", return_value="token"), patch.object(
            paypal_service.requests, "post", return_value=_Response({"verification_status": "SUCCESS"})
        ):
            parsed = service.verify_webhook(headers, event)
        self.assertEqual(parsed.event_id, "WH-EVENT-1")
        self.assertEqual(parsed.event_type, "PAYMENT.CAPTURE.COMPLETED")


class PayPalWebhookRouteTest(unittest.TestCase):
    def test_rejects_empty_webhook_payload_with_bad_request(self):
        from api import production_api
        from backend.app import app

        with patch.object(production_api, "PAYPAL_ENABLED", True):
            response = app.test_client().post(
                "/api/payments/paypal/webhook",
                data=b"",
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 400)

if __name__ == "__main__":
    unittest.main()