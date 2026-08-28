import base64
import json
import os
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict
from urllib.parse import quote

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from cryptography.x509 import load_pem_x509_certificate

from config import (
    MOCK_WECHAT_PAY,
    PUBLIC_BASE_URL,
    WECHAT_WEB_APP_ID,
    WECHAT_PAY_API_V3_KEY,
    WECHAT_PAY_APP_ID,
    WECHAT_PAY_CALLBACK_TOLERANCE_SECONDS,
    WECHAT_PAY_MCH_ID,
    WECHAT_PAY_MINIAPP_APP_ID,
    WECHAT_PAY_NOTIFY_URL,
    WECHAT_PAY_PLATFORM_CERT_PATH,
    WECHAT_PAY_PRIVATE_KEY_PATH,
    WECHAT_PAY_PUBLIC_KEY_ID,
    WECHAT_PAY_PUBLIC_KEY_PATH,
    WECHAT_PAY_RETURN_URL,
    WECHAT_PAY_SERIAL_NO,
    WECHAT_PAY_WEB_METHOD,
)


WECHAT_PAY_API_BASE = "https://api.mch.weixin.qq.com"


@dataclass
class PaymentLink:
    provider: str
    order_no: str
    payment_url: str
    mock: bool
    expires_in_seconds: int
    # native = 扫码；h5 = 跳转；jsapi = 微信内调起；oauth = 网页授权；mock = 模拟页
    method: str = "h5"
    params: Dict[str, Any] | None = None


class WeChatPayService:
    _platform_cert_lock = threading.Lock()
    _platform_cert_refresh_seconds = 11 * 60 * 60

    # 私钥内容不随请求变化，进程内缓存，避免每次下单都读盘解析
    _private_key_cache = None
    _private_key_mtime = None

    def __init__(self, db):
        self.db = db

    @staticmethod
    def _order_description(order: Dict[str, Any]) -> str:
        product_code = str(order.get("product_code") or "")
        if product_code == "flower_pack_10":
            return "绘芽花朵包"
        if product_code == "voice_clone_slot":
            return "绘芽声音复刻"
        if product_code.startswith(("vip", "svip")):
            return "绘芽会员服务"
        edition = "实物版" if order.get("edition") == "physical" else "电子版"
        return f"儿童定制绘本-{order['page_count']}页{edition}"

    def _mock_link(self, order: Dict[str, Any]) -> PaymentLink:
        url = f"{PUBLIC_BASE_URL}/pay/mock/{quote(order['order_no'])}"
        return PaymentLink("wechat_pay", order["order_no"], url, True, 1800, "mock")

    def create_h5_payment(self, order: Dict[str, Any], payer_client_ip: str) -> PaymentLink:
        """H5 支付：用于微信客户端「外部」的移动端浏览器，返回可跳转的 h5_url。"""
        if MOCK_WECHAT_PAY:
            return self._mock_link(order)

        self._validate_real_config()
        path = "/v3/pay/transactions/h5"
        body = {
            "appid": WECHAT_PAY_APP_ID,
            "mchid": WECHAT_PAY_MCH_ID,
            "description": self._order_description(order),
            "out_trade_no": order["order_no"],
            "notify_url": WECHAT_PAY_NOTIFY_URL,
            "amount": {"total": order["amount_cents"], "currency": "CNY"},
            "scene_info": {
                "payer_client_ip": payer_client_ip or "127.0.0.1",
                "h5_info": {"type": "Wap"},
            },
        }
        response = self._request("POST", path, body)
        h5_url = response.get("h5_url")
        if not h5_url:
            raise RuntimeError("微信支付未返回 h5_url")
        # 微信返回的 h5_url 只有 5 分钟有效期，且需带 redirect_url 才能在支付后跳回站点
        if WECHAT_PAY_RETURN_URL:
            separator = "&" if "?" in h5_url else "?"
            h5_url = f"{h5_url}{separator}redirect_url={quote(WECHAT_PAY_RETURN_URL, safe='')}"
        return PaymentLink("wechat_pay", order["order_no"], h5_url, False, 300, "h5")

    def create_native_payment(self, order: Dict[str, Any]) -> PaymentLink:
        """Native 扫码支付：返回二维码内容（code_url），适合 PC / 移动端网页统一展示。"""
        if MOCK_WECHAT_PAY:
            return self._mock_link(order)

        self._validate_real_config()
        path = "/v3/pay/transactions/native"
        body = {
            "appid": WECHAT_PAY_APP_ID,
            "mchid": WECHAT_PAY_MCH_ID,
            "description": self._order_description(order),
            "out_trade_no": order["order_no"],
            "notify_url": WECHAT_PAY_NOTIFY_URL,
            "amount": {"total": order["amount_cents"], "currency": "CNY"},
        }
        response = self._request("POST", path, body)
        code_url = response.get("code_url")
        if not code_url:
            raise RuntimeError("微信支付未返回 code_url")
        return PaymentLink("wechat_pay", order["order_no"], code_url, False, 7200, "native")

    def create_web_payment(
        self,
        order: Dict[str, Any],
        payer_client_ip: str = "",
        openid: str = "",
    ) -> PaymentLink:
        """网页渠道统一入口，按 WECHAT_PAY_WEB_METHOD 选择扫码或 H5。"""
        if openid:
            return self.create_web_jsapi_payment(order, openid)
        if WECHAT_PAY_WEB_METHOD == "h5":
            return self.create_h5_payment(order, payer_client_ip)
        return self.create_native_payment(order)

    def create_web_jsapi_payment(self, order: Dict[str, Any], openid: str) -> PaymentLink:
        """公众号网页 JSAPI 支付，appid 必须使用服务号 appid。"""
        params = self._create_jsapi_params(order, openid, WECHAT_WEB_APP_ID)
        return PaymentLink(
            "wechat_pay",
            order["order_no"],
            "",
            bool(params.get("mock")),
            300,
            "jsapi",
            params,
        )

    def create_jsapi_payment(self, order: Dict[str, Any], openid: str) -> Dict[str, Any]:
        """小程序 / 公众号内支付：下单拿 prepay_id，再签出前端调起支付所需参数。

        返回值可直接传给小程序 `wx.requestPayment` 或公众号 `WeixinJSBridge.invoke`。
        """
        return self._create_jsapi_params(order, openid, WECHAT_PAY_MINIAPP_APP_ID)

    def query_order(self, order_no: str) -> Dict[str, Any]:
        """按商户订单号查询微信侧支付状态，用于异步回调异常时的安全补偿。"""
        if MOCK_WECHAT_PAY:
            raise RuntimeError("模拟微信支付不支持微信侧查单")
        self._validate_real_config()
        path = (
            f"/v3/pay/transactions/out-trade-no/{quote(str(order_no), safe='')}"
            f"?mchid={quote(str(WECHAT_PAY_MCH_ID), safe='')}"
        )
        response = self._signed_request("GET", path)
        if response.status_code >= 400:
            raise RuntimeError(f"微信支付查单失败({response.status_code})：{response.text[:500]}")
        return response.json()

    def _create_jsapi_params(
        self,
        order: Dict[str, Any],
        openid: str,
        app_id: str,
    ) -> Dict[str, Any]:
        if not openid:
            raise ValueError("缺少 openid，无法创建 JSAPI 支付")
        if MOCK_WECHAT_PAY:
            return {
                "mock": True,
                "appId": app_id,
                "timeStamp": str(int(time.time())),
                "nonceStr": secrets.token_hex(16),
                "package": f"prepay_id=mock_{order['order_no']}",
                "signType": "RSA",
                "paySign": "mock_signature",
            }

        self._validate_real_config(
            require_miniapp_app_id=app_id == WECHAT_PAY_MINIAPP_APP_ID,
            require_web_app_id=app_id == WECHAT_WEB_APP_ID,
        )
        path = "/v3/pay/transactions/jsapi"
        body = {
            # JSAPI 的 appid 必须与 openid 所属应用一致，否则微信返回 APPID_MCHID_NOT_MATCH
            "appid": app_id,
            "mchid": WECHAT_PAY_MCH_ID,
            "description": self._order_description(order),
            "out_trade_no": order["order_no"],
            "notify_url": WECHAT_PAY_NOTIFY_URL,
            "amount": {"total": order["amount_cents"], "currency": "CNY"},
            "payer": {"openid": openid},
        }
        response = self._request("POST", path, body)
        prepay_id = response.get("prepay_id")
        if not prepay_id:
            raise RuntimeError("微信支付未返回 prepay_id")
        return self._build_jsapi_invoke_params(prepay_id, app_id)

    def _build_jsapi_invoke_params(self, prepay_id: str, app_id: str) -> Dict[str, Any]:
        """按微信规范对 appId\\n时间戳\\n随机串\\npackage\\n 签名，供前端调起支付。"""
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(16)
        package = f"prepay_id={prepay_id}"
        message = f"{app_id}\n{timestamp}\n{nonce}\n{package}\n"
        return {
            "mock": False,
            "appId": app_id,
            "timeStamp": timestamp,
            "nonceStr": nonce,
            "package": package,
            "signType": "RSA",
            "paySign": self._sign(message.encode("utf-8")),
        }

    def parse_callback(self, headers: Dict[str, str], raw_body: bytes) -> Dict[str, Any]:
        if MOCK_WECHAT_PAY:
            return json.loads(raw_body.decode("utf-8"))

        self._validate_real_config(require_platform_cert=False)
        verification_key = self._verification_key_path(
            self._header(headers, "Wechatpay-Serial")
        )
        self._verify_callback_signature(headers, raw_body, verification_key)
        notification = json.loads(raw_body.decode("utf-8"))
        resource = notification["resource"]
        key = WECHAT_PAY_API_V3_KEY.encode("utf-8")
        plaintext = AESGCM(key).decrypt(
            resource["nonce"].encode("utf-8"),
            base64.b64decode(resource["ciphertext"]),
            resource.get("associated_data", "").encode("utf-8"),
        )
        transaction = json.loads(plaintext.decode("utf-8"))
        return {"event_id": notification["id"], "event_type": notification["event_type"], "transaction": transaction}

    def _request(self, method: str, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        body_text = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        response = self._signed_request(method, path, body_text)
        if response.status_code >= 400:
            raise RuntimeError(f"微信支付下单失败({response.status_code})：{response.text[:500]}")
        return response.json()

    def _signed_request(self, method: str, path: str, body_text: str = ""):
        """发送 APIv3 签名请求；证书下载接口使用空请求体的 GET。"""
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(16)
        message = f"{method}\n{path}\n{timestamp}\n{nonce}\n{body_text}\n"
        signature = self._sign(message.encode("utf-8"))
        authorization = (
            'WECHATPAY2-SHA256-RSA2048 '
            f'mchid="{WECHAT_PAY_MCH_ID}",nonce_str="{nonce}",timestamp="{timestamp}",'
            f'serial_no="{WECHAT_PAY_SERIAL_NO}",signature="{signature}"'
        )
        headers = {
            "Authorization": authorization,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "KidBookAI/1.0",
        }
        # 新商户使用微信支付公钥时，请求该模式下签名的响应，避免接口响应验签不一致。
        public_key_id = self._configured_public_key_id()
        if public_key_id:
            headers["Wechatpay-Serial"] = public_key_id
        return requests.request(
            method,
            f"{WECHAT_PAY_API_BASE}{path}",
            data=body_text.encode("utf-8"),
            headers=headers,
            timeout=20,
        )

    @staticmethod
    def _configured_public_key_id() -> str:
        value = (WECHAT_PAY_PUBLIC_KEY_ID or "").strip()
        return value if value and value != "*" else ""

    @staticmethod
    def _configured_public_key_path() -> str:
        value = (WECHAT_PAY_PUBLIC_KEY_PATH or "").strip()
        return value if value and value != "*" else ""

    @classmethod
    def _verification_key_path(cls, serial: str) -> tuple[str, bool]:
        """返回验签文件及其类型；公钥模式必须与回调中的公钥 ID 完全匹配。"""
        public_key_path = cls._configured_public_key_path()
        public_key_id = cls._configured_public_key_id()
        if public_key_path or public_key_id:
            if not public_key_path or not public_key_id:
                raise RuntimeError("微信支付公钥配置不完整：需同时设置 WECHAT_PAY_PUBLIC_KEY_PATH 和 WECHAT_PAY_PUBLIC_KEY_ID")
            if not os.path.isfile(public_key_path):
                raise RuntimeError("WECHAT_PAY_PUBLIC_KEY_PATH 指向的文件不存在")
            if not serial or serial != public_key_id:
                raise PermissionError("微信支付回调公钥 ID 不匹配，请确认 WECHAT_PAY_PUBLIC_KEY_ID")
            return public_key_path, True
        return cls._ensure_platform_certificate(serial), False

    @staticmethod
    def _platform_cert_cache_dir() -> str:
        configured = (WECHAT_PAY_PLATFORM_CERT_PATH or "").strip()
        if configured and configured != "*":
            return os.path.dirname(os.path.abspath(configured))
        return os.path.dirname(os.path.abspath(WECHAT_PAY_PRIVATE_KEY_PATH))

    @classmethod
    def _platform_cert_path(cls, serial: str = "") -> str:
        configured = (WECHAT_PAY_PLATFORM_CERT_PATH or "").strip()
        if configured and configured != "*":
            return configured
        filename = f"wechatpay_{serial}.pem" if serial else "wechatpay_platform_cert.pem"
        return os.path.join(cls._platform_cert_cache_dir(), filename)

    @classmethod
    def _write_private_file(cls, path: str, content: bytes) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        fd, temporary_path = tempfile.mkstemp(
            prefix=".wechatpay-",
            suffix=".tmp",
            dir=os.path.dirname(os.path.abspath(path)),
        )
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(content)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary_path, path)
        finally:
            if os.path.exists(temporary_path):
                os.unlink(temporary_path)

    @classmethod
    def _download_platform_certificates(cls) -> Dict[str, str]:
        """下载并解密平台证书，返回平台证书序列号到本地路径的映射。"""
        cls._validate_real_config(require_platform_cert=False)
        response = cls(db=None)._signed_request("GET", "/v3/certificates")
        if response.status_code >= 400:
            raise RuntimeError(
                f"微信支付平台证书下载失败({response.status_code})：{response.text[:500]}"
            )
        encrypted_items = (response.json() or {}).get("data") or []
        if not encrypted_items:
            raise RuntimeError("微信支付平台证书接口未返回证书")

        cache_dir = cls._platform_cert_cache_dir()
        api_v3_key = WECHAT_PAY_API_V3_KEY.encode("utf-8")
        result: Dict[str, str] = {}
        latest_content = b""
        latest_effective_time = ""
        for item in encrypted_items:
            serial = str(item.get("serial_no") or "").strip()
            encrypted = item.get("encrypt_certificate") or {}
            if not serial or not encrypted:
                continue
            try:
                plaintext = AESGCM(api_v3_key).decrypt(
                    encrypted["nonce"].encode("utf-8"),
                    base64.b64decode(encrypted["ciphertext"]),
                    encrypted.get("associated_data", "").encode("utf-8"),
                )
            except (KeyError, ValueError) as exc:
                raise RuntimeError("微信支付平台证书解密失败，请检查 APIv3 密钥") from exc
            target = os.path.join(cache_dir, f"wechatpay_{serial}.pem")
            cls._write_private_file(target, plaintext)
            result[serial] = target
            effective_time = str(item.get("effective_time") or "")
            if effective_time >= latest_effective_time:
                latest_effective_time = effective_time
                latest_content = plaintext

        if latest_content:
            cls._write_private_file(cls._platform_cert_path(), latest_content)
        if not result:
            raise RuntimeError("微信支付平台证书响应缺少有效证书")
        return result

    @classmethod
    def _ensure_platform_certificate(cls, serial: str = "") -> str:
        """优先使用显式路径，否则按序列号缓存并自动刷新平台证书。"""
        configured = (WECHAT_PAY_PLATFORM_CERT_PATH or "").strip()
        configured_path = configured if configured and configured != "*" else ""
        if configured_path:
            if not os.path.isfile(configured_path):
                raise RuntimeError("WECHAT_PAY_PLATFORM_CERT_PATH 指向的文件不存在")
            return configured_path

        cached = cls._platform_cert_path(serial)
        needs_refresh = not os.path.isfile(cached)
        if not needs_refresh:
            needs_refresh = (
                time.time() - os.path.getmtime(cached)
                >= cls._platform_cert_refresh_seconds
            )
        if needs_refresh:
            with cls._platform_cert_lock:
                needs_refresh = not os.path.isfile(cached)
                if not needs_refresh:
                    needs_refresh = (
                        time.time() - os.path.getmtime(cached)
                        >= cls._platform_cert_refresh_seconds
                    )
                if needs_refresh:
                    cls._download_platform_certificates()
        if os.path.isfile(cached):
            return cached
        fallback = cls._platform_cert_path()
        if os.path.isfile(fallback):
            return fallback
        raise RuntimeError("微信支付平台证书下载后仍未找到缓存文件")

    @classmethod
    def _load_private_key(cls):
        """加载并缓存商户私钥，文件被替换（mtime 变化）时自动重载。"""
        mtime = os.path.getmtime(WECHAT_PAY_PRIVATE_KEY_PATH)
        if cls._private_key_cache is None or cls._private_key_mtime != mtime:
            with open(WECHAT_PAY_PRIVATE_KEY_PATH, "rb") as source:
                cls._private_key_cache = serialization.load_pem_private_key(
                    source.read(), password=None
                )
            cls._private_key_mtime = mtime
        return cls._private_key_cache

    def _sign(self, message: bytes) -> str:
        signature = self._load_private_key().sign(message, padding.PKCS1v15(), hashes.SHA256())
        return base64.b64encode(signature).decode("ascii")

    @staticmethod
    def _header(headers: Dict[str, str], name: str) -> str:
        """HTTP 头大小写不敏感，但传进来的可能是普通 dict，这里逐一兜底。"""
        for key in (name, name.lower(), name.upper(), name.replace("-", "_").upper()):
            value = headers.get(key)
            if value:
                return str(value).strip()
        return ""

    def _verify_callback_signature(
        self,
        headers: Dict[str, str],
        raw_body: bytes,
        verification_key: tuple[str, bool] | None = None,
    ) -> None:
        timestamp = self._header(headers, "Wechatpay-Timestamp")
        nonce = self._header(headers, "Wechatpay-Nonce")
        signature = self._header(headers, "Wechatpay-Signature")
        serial = self._header(headers, "Wechatpay-Serial")
        if not timestamp or not nonce or not signature:
            raise PermissionError("微信支付回调缺少验签头")

        # --- 防重放：拒绝时间戳偏离过大的回调 ---
        # 仅验签无法阻止攻击者截获一条合法回调后反复重放；微信官方要求拒绝超过 5 分钟的请求。
        try:
            request_ts = int(timestamp)
        except (TypeError, ValueError) as exc:
            raise PermissionError("微信支付回调时间戳非法") from exc
        drift = abs(int(time.time()) - request_ts)
        if drift > WECHAT_PAY_CALLBACK_TOLERANCE_SECONDS:
            raise PermissionError(
                f"微信支付回调时间戳偏离 {drift}s，超过容差 "
                f"{WECHAT_PAY_CALLBACK_TOLERANCE_SECONDS}s，拒绝以防重放"
            )

        key_path, using_public_key = verification_key or (
            self._verification_key_path(serial)
        )
        with open(key_path, "rb") as source:
            key_data = source.read()
        if using_public_key:
            public_key = load_pem_public_key(key_data)
        else:
            certificate = load_pem_x509_certificate(key_data)
            # --- 校验平台证书序列号：确保签名用的是我们信任的那张平台证书 ---
            if serial:
                local_serial = format(certificate.serial_number, "X").lstrip("0").upper()
                remote_serial = serial.lstrip("0").upper()
                if remote_serial != local_serial:
                    raise PermissionError(
                        f"微信支付回调平台证书序列号不匹配（回调 {serial}），"
                        "请确认 WECHAT_PAY_PLATFORM_CERT_PATH 是否为最新平台证书"
                    )
            public_key = certificate.public_key()

        # 直接拼接原始字节，避免非法 UTF-8 导致解码后与微信签名的原文不一致
        message = timestamp.encode("utf-8") + b"\n" + nonce.encode("utf-8") + b"\n" + raw_body + b"\n"
        public_key.verify(
            base64.b64decode(signature),
            message,
            padding.PKCS1v15(),
            hashes.SHA256(),
        )

    @staticmethod
    def _validate_real_config(
        require_platform_cert: bool = False,
        require_miniapp_app_id: bool = False,
        require_web_app_id: bool = False,
    ) -> None:
        required = {
            "WECHAT_PAY_MCH_ID": WECHAT_PAY_MCH_ID,
            "WECHAT_PAY_APP_ID": WECHAT_PAY_APP_ID,
            "WECHAT_PAY_SERIAL_NO": WECHAT_PAY_SERIAL_NO,
            "WECHAT_PAY_PRIVATE_KEY_PATH": WECHAT_PAY_PRIVATE_KEY_PATH,
            "WECHAT_PAY_API_V3_KEY": WECHAT_PAY_API_V3_KEY,
            "WECHAT_PAY_NOTIFY_URL": WECHAT_PAY_NOTIFY_URL,
        }
        if require_platform_cert:
            required["WECHAT_PAY_PLATFORM_CERT_PATH"] = WECHAT_PAY_PLATFORM_CERT_PATH
        if require_miniapp_app_id:
            required["WECHAT_PAY_MINIAPP_APP_ID"] = WECHAT_PAY_MINIAPP_APP_ID
        if require_web_app_id:
            required["WECHAT_WEB_APP_ID"] = WECHAT_WEB_APP_ID
        missing = [name for name, value in required.items() if not value or value == "*"]
        if len(WECHAT_PAY_API_V3_KEY.encode("utf-8")) != 32:
            missing.append("WECHAT_PAY_API_V3_KEY(必须32字节)")
        file_keys = ["WECHAT_PAY_PRIVATE_KEY_PATH"]
        if require_platform_cert:
            file_keys.append("WECHAT_PAY_PLATFORM_CERT_PATH")
        for key in file_keys:
            value = required.get(key, "")
            if value and value != "*" and not os.path.isfile(value):
                missing.append(f"{key}(文件不存在)")
        if missing:
            raise RuntimeError("真实微信支付配置不完整：" + "、".join(sorted(set(missing))))

