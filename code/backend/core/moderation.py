import base64
import hashlib
import json
import os
from dataclasses import dataclass

import requests

from config import (
    PHOTO_MODERATION_API_KEY,
    PHOTO_MODERATION_ENDPOINT,
    PHOTO_MODERATION_MODE,
    TENCENT_IMS_BIZ_TYPE,
    TENCENT_IMS_REGION,
    TENCENT_IMS_SECRET_ID,
    TENCENT_IMS_SECRET_KEY,
)


@dataclass
class ModerationResult:
    allowed: bool
    reason: str
    provider: str
    digest: str


class PhotoModerationService:
    """儿童照片内容安全审核入口。"""

    def review(self, file_path: str) -> ModerationResult:
        if not os.path.isfile(file_path):
            return ModerationResult(False, "图片文件不存在", "local", "")

        digest = self._digest(file_path)
        if PHOTO_MODERATION_MODE == "mock":
            return ModerationResult(True, "本地模拟审核通过", "mock", digest)

        if PHOTO_MODERATION_MODE == "tencent":
            return self._review_with_tencent(file_path, digest)

        if not PHOTO_MODERATION_ENDPOINT or not PHOTO_MODERATION_API_KEY:
            return ModerationResult(False, "照片审核服务未配置，已按严格模式拒绝上传", "unconfigured", digest)

        try:
            with open(file_path, "rb") as image_file:
                response = requests.post(
                    PHOTO_MODERATION_ENDPOINT,
                    headers={"Authorization": f"Bearer {PHOTO_MODERATION_API_KEY}"},
                    files={"image": (os.path.basename(file_path), image_file)},
                    timeout=30,
                )
            response.raise_for_status()
            payload = response.json()
            allowed = bool(payload.get("allowed", False))
            return ModerationResult(
                allowed,
                str(payload.get("reason", "审核通过" if allowed else "图片可能包含不适宜内容")),
                str(payload.get("provider", "custom")),
                digest,
            )
        except Exception as exc:
            return ModerationResult(False, f"照片审核服务异常：{exc}", "error", digest)

    @staticmethod
    def _digest(file_path: str) -> str:
        sha256 = hashlib.sha256()
        with open(file_path, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                sha256.update(chunk)
        return sha256.hexdigest()

    @staticmethod
    def _review_with_tencent(file_path: str, digest: str) -> ModerationResult:
        """使用腾讯云 IMS 的同步图片审核接口，不将原图写入第三方对象存储。"""
        if not TENCENT_IMS_SECRET_ID or not TENCENT_IMS_SECRET_KEY:
            return ModerationResult(False, "腾讯云图片审核密钥未配置", "tencent", digest)

        try:
            with open(file_path, "rb") as image_file:
                file_content = base64.b64encode(image_file.read()).decode("ascii")
            # 腾讯云 FileContent 连同请求体必须小于 10 MiB；明确返回可操作的提示。
            if len(file_content) >= 10 * 1024 * 1024:
                return ModerationResult(False, "图片过大，腾讯云审核仅支持 Base64 内容小于 10MB", "tencent", digest)

            from tencentcloud.common import credential
            from tencentcloud.common.profile.client_profile import ClientProfile
            from tencentcloud.common.profile.http_profile import HttpProfile
            from tencentcloud.ims.v20201229 import ims_client, models

            http_profile = HttpProfile()
            http_profile.endpoint = "ims.tencentcloudapi.com"
            client_profile = ClientProfile()
            client_profile.httpProfile = http_profile
            client = ims_client.ImsClient(
                credential.Credential(TENCENT_IMS_SECRET_ID, TENCENT_IMS_SECRET_KEY),
                TENCENT_IMS_REGION,
                client_profile,
            )
            request = models.ImageModerationRequest()
            request.from_json_string(json.dumps({
                "BizType": TENCENT_IMS_BIZ_TYPE,
                "DataId": f"photo_{digest[:32]}",
                "FileContent": file_content,
            }))
            payload = json.loads(client.ImageModeration(request).to_json_string())
            suggestion = str(payload.get("Suggestion", "Block")).strip().lower()
            label = str(payload.get("Label", "")).strip()
            sub_label = str(payload.get("SubLabel", "")).strip()
            score = payload.get("Score")
            detail = " / ".join(part for part in (label, sub_label) if part)
            if score is not None:
                detail = f"{detail}（置信度 {score}）" if detail else f"置信度 {score}"

            if suggestion == "pass":
                return ModerationResult(True, "腾讯云审核通过", "tencent", digest)
            if suggestion == "review":
                reason = "腾讯云判定为疑似违规，需要人工复核"
            else:
                reason = "腾讯云判定图片不通过"
            if detail:
                reason = f"{reason}：{detail}"
            return ModerationResult(False, reason, "tencent", digest)
        except ImportError:
            return ModerationResult(False, "腾讯云 SDK 未安装，请重新构建部署镜像", "tencent", digest)
        except Exception as exc:
            return ModerationResult(False, f"腾讯云图片审核调用失败：{exc}", "tencent", digest)
