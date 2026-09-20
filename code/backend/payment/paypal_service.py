"""PayPal Checkout REST adapter for USD orders."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, Mapping
from urllib.parse import urlencode

import requests

from config import (
    PAYPAL_API_BASE,
    PAYPAL_CANCEL_URL,
    PAYPAL_CLIENT_ID,
    PAYPAL_CLIENT_SECRET,
    PAYPAL_ENABLED,
    PAYPAL_RETURN_URL,
    PAYPAL_WEBHOOK_ID,
)
from .payment_service import PaymentLink


@dataclass(frozen=True)
class PayPalWebhookEvent:
    event_id: str
    event_type: str
    resource: Dict[str, Any]
    raw: Dict[str, Any]


class PayPalService:
    """Creates USD Checkout orders and verifies webhooks with PayPal's API."""

    def _validate_config(self, *, webhook: bool = False) -> None:
        missing = []
        if not PAYPAL_ENABLED:
            missing.append("PAYPAL_ENABLED")
        if not PAYPAL_CLIENT_ID:
            missing.append("PAYPAL_CLIENT_ID")
        if not PAYPAL_CLIENT_SECRET:
            missing.append("PAYPAL_CLIENT_SECRET")
        if webhook and not PAYPAL_WEBHOOK_ID:
            missing.append("PAYPAL_WEBHOOK_ID")
        if missing:
            raise RuntimeError("PayPal 配置不完整：" + "、".join(missing))

    def _access_token(self) -> str:
        self._validate_config()
        response = requests.post(
            f"{PAYPAL_API_BASE}/v1/oauth2/token",
            auth=(PAYPAL_CLIENT_ID, PAYPAL_CLIENT_SECRET),
            data={"grant_type": "client_credentials"},
            headers={"Accept": "application/json", "Accept-Language": "en_US"},
            timeout=20,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"PayPal access token request failed ({response.status_code})")
        token = str((response.json() or {}).get("access_token") or "").strip()
        if not token:
            raise RuntimeError("PayPal did not return an access token")
        return token

    @staticmethod
    def _amount(cents: int) -> str:
        return f"{Decimal(int(cents)) / Decimal(100):.2f}"

    @staticmethod
    def _description(order: Mapping[str, Any]) -> str:
        edition = "printed" if order.get("edition") == "physical" else "digital"
        return f"TrueMiwa personalized {edition} storybook ({int(order.get('page_count') or 0)} pages)"

    def create_checkout_order(self, order: Mapping[str, Any]) -> PaymentLink:
        self._validate_config()
        if str(order.get("currency") or "").upper() != "USD":
            raise ValueError("PayPal order currency must be USD")
        order_no = str(order.get("order_no") or "").strip()
        if not order_no:
            raise ValueError("Missing merchant order number")
        query = urlencode({"order_no": order_no})
        body = {
            "intent": "CAPTURE",
            "purchase_units": [{
                "reference_id": order_no,
                "custom_id": order_no,
                "description": self._description(order),
                "amount": {"currency_code": "USD", "value": self._amount(int(order["amount_cents"]))},
            }],
            "application_context": {
                "brand_name": "TrueMiwa",
                "landing_page": "LOGIN",
                "user_action": "PAY_NOW",
                "return_url": f"{PAYPAL_RETURN_URL}?{query}",
                "cancel_url": f"{PAYPAL_CANCEL_URL}?{query}",
            },
        }
        response = requests.post(
            f"{PAYPAL_API_BASE}/v2/checkout/orders",
            json=body,
            headers={
                "Authorization": f"Bearer {self._access_token()}",
                "Content-Type": "application/json",
                "PayPal-Request-Id": f"truemiwa-{order_no}",
            },
            timeout=20,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"PayPal order creation failed ({response.status_code})")
        payload = response.json() or {}
        paypal_order_id = str(payload.get("id") or "").strip()
        approve_url = next(
            (item.get("href") for item in payload.get("links", []) if item.get("rel") == "approve"),
            "",
        )
        if not paypal_order_id or not approve_url:
            raise RuntimeError("PayPal did not return an approval URL")
        return PaymentLink(
            "paypal", order_no, str(approve_url), False, 1800, "redirect",
            {"paypal_order_id": paypal_order_id},
        )


    def get_checkout_order(self, paypal_order_id: str) -> Dict[str, Any]:
        """Read the authoritative checkout order before accepting a capture event."""
        self._validate_config()
        response = requests.get(
            f"{PAYPAL_API_BASE}/v2/checkout/orders/{paypal_order_id}",
            headers={"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json"},
            timeout=20,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"PayPal order lookup failed ({response.status_code})")
        payload = response.json() or {}
        if str(payload.get("id") or "") != str(paypal_order_id):
            raise ValueError("PayPal order ID mismatch")
        return payload

    def capture_checkout_order(self, paypal_order_id: str) -> Dict[str, Any]:
        """Capture an approved order and return PayPal's authoritative result."""
        self._validate_config()
        paypal_order_id = str(paypal_order_id or "").strip()
        if not paypal_order_id:
            raise ValueError("PayPal order ID is required")

        checkout = self.get_checkout_order(paypal_order_id)
        status = str(checkout.get("status") or "").upper()
        if status == "COMPLETED":
            return checkout
        if status != "APPROVED":
            raise RuntimeError(f"PayPal checkout order is not approved ({status or 'UNKNOWN'})")

        response = requests.post(
            f"{PAYPAL_API_BASE}/v2/checkout/orders/{paypal_order_id}/capture",
            json={},
            headers={
                "Authorization": f"Bearer {self._access_token()}",
                "Content-Type": "application/json",
                "PayPal-Request-Id": f"truemiwa-capture-{paypal_order_id}",
            },
            timeout=20,
        )
        if response.status_code >= 400:
            # A simultaneous webhook/return may have captured it already.
            if response.status_code in {409, 422}:
                latest = self.get_checkout_order(paypal_order_id)
                if str(latest.get("status") or "").upper() == "COMPLETED":
                    return latest
            raise RuntimeError(f"PayPal order capture failed ({response.status_code})")
        payload = response.json() or {}
        if str(payload.get("id") or "") != paypal_order_id:
            raise ValueError("PayPal capture order ID mismatch")
        return payload

    def verify_webhook(self, headers: Mapping[str, str], event: Mapping[str, Any]) -> PayPalWebhookEvent:
        self._validate_config(webhook=True)
        required_headers = {
            "auth_algo": self._header(headers, "PAYPAL-AUTH-ALGO"),
            "cert_url": self._header(headers, "PAYPAL-CERT-URL"),
            "transmission_id": self._header(headers, "PAYPAL-TRANSMISSION-ID"),
            "transmission_sig": self._header(headers, "PAYPAL-TRANSMISSION-SIG"),
            "transmission_time": self._header(headers, "PAYPAL-TRANSMISSION-TIME"),
        }
        if not all(required_headers.values()):
            raise PermissionError("PayPal webhook missing verification headers")
        verification = {
            **required_headers,
            "webhook_id": PAYPAL_WEBHOOK_ID,
            "webhook_event": dict(event),
        }
        response = requests.post(
            f"{PAYPAL_API_BASE}/v1/notifications/verify-webhook-signature",
            json=verification,
            headers={"Authorization": f"Bearer {self._access_token()}", "Content-Type": "application/json"},
            timeout=20,
        )
        if response.status_code >= 400:
            raise PermissionError("PayPal webhook verification request failed")
        if str((response.json() or {}).get("verification_status") or "").upper() != "SUCCESS":
            raise PermissionError("PayPal webhook signature verification failed")
        event_id = str(event.get("id") or "").strip()
        event_type = str(event.get("event_type") or "").strip()
        resource = event.get("resource")
        if not event_id or not event_type or not isinstance(resource, dict):
            raise ValueError("Invalid PayPal webhook payload")
        return PayPalWebhookEvent(event_id, event_type, resource, dict(event))

    @staticmethod
    def _header(headers: Mapping[str, str], name: str) -> str:
        for key, value in headers.items():
            if str(key).lower() == name.lower() and value:
                return str(value).strip()
        return ""