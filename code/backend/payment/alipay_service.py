import base64
import json
import os
import textwrap
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Mapping
from urllib.parse import urlencode

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from config import (
    ALIPAY_APP_ID,
    ALIPAY_APP_PRIVATE_KEY_PATH,
    ALIPAY_GATEWAY_URL,
    ALIPAY_NOTIFY_URL,
    ALIPAY_PUBLIC_KEY,
    ALIPAY_PUBLIC_KEY_PATH,
    ALIPAY_RETURN_URL,
    ALIPAY_SELLER_ID,
    BASE_DIR,
)

from .payment_service import PaymentLink


@dataclass(frozen=True)
class AlipayNotification:
    order_no: str
    trade_no: str
    trade_status: str
    total_amount: Decimal
    raw: Dict[str, str]


class AlipayService:
    """支付宝开放平台公钥模式（RSA2）网页支付适配。"""

    _app_private_key = None
    _app_private_key_source = None
    _alipay_public_key = None
    _alipay_public_key_source = None

    def __init__(self, db):
        self.db = db

    @staticmethod
    def _pem_bytes(value: str, label: str) -> bytes:
        cleaned = "".join(str(value or "").strip().split())
        if not cleaned:
            raise RuntimeError(f"支付宝{label}为空")
        if "-----BEGIN" in str(value):
            return str(value).strip().encode("ascii")
        body = "\n".join(textwrap.wrap(cleaned, 64))
        return f"-----BEGIN {label}-----\n{body}\n-----END {label}-----\n".encode("ascii")

    @staticmethod
    def _read_key_source(path: str, inline_value: str = "") -> tuple[str, str]:
        path = str(path or "").strip()
        if path and path not in {"*", "change-me"}:
            resolved = os.path.abspath(path)
            if not os.path.isfile(resolved):
                # Docker 使用 /app/secrets；本地开发仓库则把同名文件放在 <repo>/secrets。
                local_secret_path = os.path.join(
                    os.path.dirname(BASE_DIR), "secrets", os.path.basename(path)
                )
                if os.path.isfile(local_secret_path):
                    resolved = local_secret_path
                else:
                    raise RuntimeError(f"支付宝密钥文件不存在：{resolved}")
            with open(resolved, "r", encoding="utf-8") as source:
                return source.read(), f"{resolved}:{os.path.getmtime(resolved)}"
        if inline_value:
            return inline_value, f"inline:{hash(inline_value)}"
        raise RuntimeError("支付宝密钥未配置")

    @classmethod
    def _load_app_private_key(cls):
        raw, source_id = cls._read_key_source(ALIPAY_APP_PRIVATE_KEY_PATH)
        if cls._app_private_key is None or cls._app_private_key_source != source_id:
            cls._app_private_key = serialization.load_pem_private_key(
                cls._pem_bytes(raw, "PRIVATE KEY"),
                password=None,
            )
            cls._app_private_key_source = source_id
        return cls._app_private_key

    @classmethod
    def _load_alipay_public_key(cls):
        raw, source_id = cls._read_key_source(ALIPAY_PUBLIC_KEY_PATH, ALIPAY_PUBLIC_KEY)
        if cls._alipay_public_key is None or cls._alipay_public_key_source != source_id:
            cls._alipay_public_key = serialization.load_pem_public_key(
                cls._pem_bytes(raw, "PUBLIC KEY")
            )
            cls._alipay_public_key_source = source_id
        return cls._alipay_public_key

    @staticmethod
    def _canonical_content(
        params: Mapping[str, Any], *, include_sign_type: bool = False
    ) -> str:
        items = []
        for key in sorted(params):
            # 支付宝网关的请求验签字符串包含 sign_type；但支付宝的异步
            # 通知/同步返回验签不包含它。调用方据场景显式选择，避免混用。
            if key == "sign" or (key == "sign_type" and not include_sign_type):
                continue
            value = params[key]
            if value is None or value == "":
                continue
            items.append(f"{key}={value}")
        return "&".join(items)

    @classmethod
    def _sign(cls, content: str) -> str:
        signature = cls._load_app_private_key().sign(
            content.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return base64.b64encode(signature).decode("ascii")

    @classmethod
    def verify_signature(cls, params: Mapping[str, Any]) -> None:
        signature = str(params.get("sign", "") or "").strip()
        if not signature:
            raise PermissionError("支付宝通知缺少签名")
        content = cls._canonical_content(params)
        try:
            cls._load_alipay_public_key().verify(
                base64.b64decode(signature, validate=True),
                content.encode("utf-8"),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        except (InvalidSignature, ValueError, TypeError) as exc:
            raise PermissionError("支付宝通知验签失败") from exc

    @staticmethod
    def _validate_config() -> None:
        missing = []
        if not ALIPAY_APP_ID or ALIPAY_APP_ID in {"*", "change-me"}:
            missing.append("ALIPAY_APP_ID")
        if not ALIPAY_SELLER_ID or ALIPAY_SELLER_ID in {"*", "change-me"}:
            missing.append("ALIPAY_SELLER_ID")
        if not ALIPAY_APP_PRIVATE_KEY_PATH or ALIPAY_APP_PRIVATE_KEY_PATH in {"*", "change-me"}:
            missing.append("ALIPAY_APP_PRIVATE_KEY_PATH")
        if (
            (not ALIPAY_PUBLIC_KEY_PATH or ALIPAY_PUBLIC_KEY_PATH in {"*", "change-me"})
            and not ALIPAY_PUBLIC_KEY
        ):
            missing.append("ALIPAY_PUBLIC_KEY_PATH 或 ALIPAY_PUBLIC_KEY")
        if missing:
            raise RuntimeError("支付宝配置不完整：" + "、".join(missing))

    @staticmethod
    def _subject(order: Dict[str, Any]) -> str:
        product_code = str(order.get("product_code", ""))
        if product_code.startswith(("vip_", "svip_")):
            return "绘芽会员服务"
        edition = "实物版" if order.get("edition") == "physical" else "电子版"
        return f"绘芽儿童定制绘本-{edition}"

    def _create_payment(self, order: Dict[str, Any], method: str, product_code: str) -> PaymentLink:
        self._validate_config()
        total_amount = f"{Decimal(int(order['amount_cents'])) / Decimal(100):.2f}"
        biz_content = {
            "out_trade_no": order["order_no"],
            "total_amount": total_amount,
            "subject": self._subject(order),
            "product_code": product_code,
            "timeout_express": "30m",
        }
        params = {
            "app_id": ALIPAY_APP_ID,
            "method": method,
            "format": "JSON",
            "charset": "utf-8",
            "sign_type": "RSA2",
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "version": "1.0",
            "notify_url": ALIPAY_NOTIFY_URL,
            "return_url": ALIPAY_RETURN_URL,
            "biz_content": json.dumps(biz_content, ensure_ascii=False, separators=(",", ":")),
        }
        # 网关页面会将 sign_type 纳入请求验签字符串。若不参与签名，会触发
        # invalid-signature，即使应用私钥和后台应用公钥完全匹配。
        params["sign"] = self._sign(
            self._canonical_content(params, include_sign_type=True)
        )
        payment_url = f"{ALIPAY_GATEWAY_URL}?{urlencode(params)}"
        return PaymentLink("alipay", order["order_no"], payment_url, False, 1800, "redirect")

    def create_web_payment(self, order: Dict[str, Any]) -> PaymentLink:
        """Create an Alipay computer-website payment redirect."""
        return self._create_payment(order, "alipay.trade.page.pay", "FAST_INSTANT_TRADE_PAY")

    def create_wap_payment(self, order: Dict[str, Any]) -> PaymentLink:
        """Create an Alipay mobile-website (WAP) payment redirect."""
        return self._create_payment(order, "alipay.trade.wap.pay", "QUICK_WAP_WAY")

    def parse_notification(self, params: Mapping[str, Any]) -> AlipayNotification:
        self._validate_config()
        normalized = {str(key): str(value) for key, value in params.items()}
        self.verify_signature(normalized)
        if normalized.get("app_id") != ALIPAY_APP_ID:
            raise PermissionError("支付宝通知 APPID 不匹配")
        if normalized.get("seller_id") != ALIPAY_SELLER_ID:
            raise PermissionError("支付宝通知商户 PID 不匹配")
        try:
            total_amount = Decimal(normalized.get("total_amount", ""))
        except InvalidOperation as exc:
            raise ValueError("支付宝通知金额无效") from exc
        order_no = normalized.get("out_trade_no", "").strip()
        trade_no = normalized.get("trade_no", "").strip()
        trade_status = normalized.get("trade_status", "").strip()
        if not order_no or not trade_no or not trade_status:
            raise ValueError("支付宝通知缺少订单号、交易号或交易状态")
        return AlipayNotification(
            order_no=order_no,
            trade_no=trade_no,
            trade_status=trade_status,
            total_amount=total_amount,
            raw=normalized,
        )

    def verify_return(self, params: Mapping[str, Any]) -> str:
        self._validate_config()
        normalized = {str(key): str(value) for key, value in params.items()}
        self.verify_signature(normalized)
        if normalized.get("app_id") != ALIPAY_APP_ID:
            raise PermissionError("支付宝同步返回 APPID 不匹配")
        seller_id = normalized.get("seller_id")
        if seller_id and seller_id != ALIPAY_SELLER_ID:
            raise PermissionError("支付宝同步返回商户 PID 不匹配")
        order_no = normalized.get("out_trade_no", "").strip()
        if not order_no:
            raise ValueError("支付宝同步返回缺少订单号")
        return order_no
