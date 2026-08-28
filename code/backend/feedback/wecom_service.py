import logging
import os
import threading
import time
import uuid
from typing import Any, Dict, Optional

import requests

from config import MOCK_WECOM, WECOM_CORP_ID, WECOM_KF_ID, WECOM_SECRET


logger = logging.getLogger(__name__)
WECOM_API_BASE = "https://qyapi.weixin.qq.com/cgi-bin"


class WeComCustomerService:
    """企业微信「微信客服」出站适配器；回调入站由 API 层负责转换为统一消息。"""

    def __init__(self):
        self._token = ""
        self._token_expires_at = 0.0
        self._lock = threading.Lock()

    def send_text(self, external_user_id: str, content: str, open_kfid: str = "") -> Dict[str, Any]:
        if MOCK_WECOM:
            logger.info("MOCK_WECOM text delivered chars=%s", len(content or ""))
            return {"errcode": 0, "errmsg": "ok", "msgid": f"mock-{uuid.uuid4().hex}"}
        body = {
            "touser": external_user_id,
            "open_kfid": open_kfid or WECOM_KF_ID,
            "msgid": uuid.uuid4().hex,
            "msgtype": "text",
            "text": {"content": content},
        }
        return self._post("/kf/send_msg", body)

    def send_file(
        self,
        external_user_id: str,
        file_path: str,
        open_kfid: str = "",
        fallback_url: str = "",
    ) -> Dict[str, Any]:
        if MOCK_WECOM:
            logger.info("MOCK_WECOM file delivered")
            return {"errcode": 0, "errmsg": "ok", "msgid": f"mock-{uuid.uuid4().hex}", "file_path": file_path}
        try:
            media_id = self.upload_media(file_path, media_type="file")
            return self._post(
                "/kf/send_msg",
                {
                    "touser": external_user_id,
                    "open_kfid": open_kfid or WECOM_KF_ID,
                    "msgid": uuid.uuid4().hex,
                    "msgtype": "file",
                    "file": {"media_id": media_id},
                },
            )
        except Exception:
            logger.exception("企业微信文件发送失败")
            if fallback_url:
                return self.send_text(external_user_id, f"绘本已生成，点击下载：{fallback_url}", open_kfid)
            raise

    def upload_media(self, file_path: str, media_type: str = "file") -> str:
        if not os.path.isfile(file_path):
            raise FileNotFoundError(file_path)
        token = self._access_token()
        with open(file_path, "rb") as source:
            response = requests.post(
                f"{WECOM_API_BASE}/media/upload",
                params={"access_token": token, "type": media_type},
                files={"media": (os.path.basename(file_path), source)},
                timeout=60,
            )
        payload = response.json()
        if response.status_code >= 400 or payload.get("errcode", 0) != 0:
            raise RuntimeError(f"企业微信上传文件失败：{payload}")
        return payload["media_id"]

    def sync_messages(self, cursor: str = "", token: str = "", limit: int = 1000) -> Dict[str, Any]:
        body: Dict[str, Any] = {"limit": min(max(limit, 1), 1000), "voice_format": 0}
        if cursor:
            body["cursor"] = cursor
        if token:
            body["token"] = token
        if WECOM_KF_ID and WECOM_KF_ID != "*":
            body["open_kfid"] = WECOM_KF_ID
        return self._post("/kf/sync_msg", body)

    def _post(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        token = self._access_token()
        response = requests.post(
            f"{WECOM_API_BASE}{path}",
            params={"access_token": token},
            json=body,
            timeout=30,
        )
        payload = response.json()
        if response.status_code >= 400 or payload.get("errcode", 0) != 0:
            raise RuntimeError(f"企业微信接口失败：{payload}")
        return payload

    def _access_token(self) -> str:
        if MOCK_WECOM:
            return "mock"
        self._validate_real_config()
        now = time.time()
        with self._lock:
            if self._token and now < self._token_expires_at:
                return self._token
            response = requests.get(
                f"{WECOM_API_BASE}/gettoken",
                params={"corpid": WECOM_CORP_ID, "corpsecret": WECOM_SECRET},
                timeout=20,
            )
            payload = response.json()
            if response.status_code >= 400 or payload.get("errcode", 0) != 0:
                raise RuntimeError(f"企业微信 access_token 获取失败：{payload}")
            self._token = payload["access_token"]
            self._token_expires_at = now + int(payload.get("expires_in", 7200)) - 300
            return self._token

    @staticmethod
    def _validate_real_config() -> None:
        missing = [
            name
            for name, value in {
                "WECOM_CORP_ID": WECOM_CORP_ID,
                "WECOM_SECRET": WECOM_SECRET,
                "WECOM_KF_ID": WECOM_KF_ID,
            }.items()
            if not value or value == "*"
        ]
        if missing:
            raise RuntimeError("真实企业微信配置不完整：" + "、".join(missing))
