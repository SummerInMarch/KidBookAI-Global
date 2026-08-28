# explain/clone_service.py
# ============================================================
# 声音复刻（voice_clone 2.0）—— SVIP「用爸爸妈妈的声音讲绘本」
#
# ⚠️ 计费提醒（来自官方文档）：
#     「首次调用合成接口即视为转正并收取音色槽位费」
# 所以复刻完成后**不能**直接拿去合成。本模块把音色状态分成两段：
#     pending  —— 复刻好了，只能试听 demo_audio（不计费）
#     active   —— 家长确认满意后才置为可用，此后合成才会触发槽位费
# 状态流转由 confirm_voice() 显式驱动，避免误触发计费。
# ============================================================

import base64
import logging
import os
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import requests

from .tts_service import TTS_DATA_DIR

from config import (
    CLONE_MAX_AUDIO_BYTES,
    MOCK_TTS,
    TTS_REQUEST_TIMEOUT_SECONDS,
    VOLCANO_CLONE_API_URL,
    VOLCANO_CLONE_DEMO_TEXT,
    VOLCANO_CLONE_DENOISE,
    VOLCANO_CLONE_ID_PREFIX,
    VOLCANO_CLONE_MODE,
    VOLCANO_CLONE_SPEAKER_IDS,
    VOLCANO_TTS_API_KEY,
)

logger = logging.getLogger(__name__)

# 训练状态：2=Success、4=Active 都可用于合成
STATUS_NOT_FOUND, STATUS_TRAINING, STATUS_SUCCESS, STATUS_FAILED, STATUS_ACTIVE = 0, 1, 2, 3, 4
USABLE_STATUSES = {STATUS_SUCCESS, STATUS_ACTIVE}

SUPPORTED_FORMATS = {"wav", "mp3", "ogg", "m4a", "aac", "pcm"}

# 官方用于拦截与精品音色冲突的命名规则，本地先校验一遍，
# 避免拿一次宝贵的训练次数去换一个格式错误。
_BLOCKED_NAME_RE = re.compile(
    r"^((?i:S_|ICL_|MIX_|DiT_|BV)|[a-z]{2}_|"
    r"(?i:(wvae|moon|mercury|venus|earth|mars|jupiter|saturn|uranus|neptune|pluto|umm)_)).*"
    r"|.*_(?i:bigtts|bigtts_cc|tob|cs_tob|streaming)$"
    r"|^[^a-zA-Z]|.*[-_]$|^.{0,7}$|^.{257,}$|.*[^a-zA-Z0-9_-].*"
)


class CloneError(RuntimeError):
    """复刻失败，消息可直接展示给用户。"""


@dataclass
class ClonedVoice:
    voice_id: str                 # 合成时传给 TTS 的 speaker
    name: str                     # 展示名，如「妈妈」
    status: str                   # pending（待确认试听）| active（已确认，可用）
    demo_audio_file: str = ""     # 本地缓存的试听文件名（见下方说明）
    demo_audio_url: str = ""      # 官方返回的原始链接，仅 1 小时有效，仅作兜底
    available_training_times: int = 0
    provider: str = "volcano"
    created_at: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "voice_id": self.voice_id,
            "name": self.name,
            "status": self.status,
            "demo_audio_file": self.demo_audio_file,
            "demo_audio_url": self.demo_audio_url,
            "available_training_times": self.available_training_times,
            "provider": self.provider,
            "created_at": self.created_at,
            **self.extra,
        }


class VoiceCloneService:
    """上传家长录音 → 复刻音色 → 返回可试听的音色。"""

    def __init__(self, mock: Optional[bool] = None):
        # 复刻和合成用同一套凭证，跟随 MOCK_TTS
        self.mock = MOCK_TTS if mock is None else mock

    # ------------------------------------------------------------------
    # 音色 ID
    # ------------------------------------------------------------------

    @staticmethod
    def build_custom_speaker_id(user_id: int) -> str:
        """生成合规的自定义音色 ID。

        规则：8~256 字符、仅 [A-Za-z0-9_-]、必须字母开头、不能以 -/_ 结尾，
        且不能命中官方保留前缀（S_、ICL_、行星名_、两位小写字母+下划线 等）。
        """
        prefix = re.sub(r"[^A-Za-z0-9]", "", VOLCANO_CLONE_ID_PREFIX) or "KidBookAI"
        if not prefix[0].isalpha():
            prefix = "K" + prefix
        candidate = f"{prefix}u{user_id}{uuid.uuid4().hex[:8]}"
        if _BLOCKED_NAME_RE.match(candidate):
            raise CloneError(f"生成的音色 ID 不符合平台命名规范：{candidate}")
        return candidate

    @staticmethod
    def validate_speaker_id(speaker_id: str) -> None:
        if _BLOCKED_NAME_RE.match(speaker_id or ""):
            raise CloneError(f"音色 ID 不符合平台命名规范：{speaker_id}")

    # ------------------------------------------------------------------
    # 复刻
    # ------------------------------------------------------------------

    def clone(
        self,
        user_id: int,
        audio_bytes: bytes,
        voice_name: str,
        audio_format: str = "wav",
        reference_text: str = "",
        existing_voice_id: str = "",
    ) -> ClonedVoice:
        """上传录音并复刻。返回的音色处于 pending 状态，只能试听。

        existing_voice_id 非空时复用同一音色槽重新训练（会消耗一次训练次数）。
        """
        if not audio_bytes:
            raise CloneError("录音内容为空，请重新录制")
        if len(audio_bytes) > CLONE_MAX_AUDIO_BYTES:
            raise CloneError("录音文件太大，请控制在 10MB 以内")
        audio_format = (audio_format or "wav").lower()
        if audio_format not in SUPPORTED_FORMATS:
            raise CloneError(f"不支持的音频格式：{audio_format}")

        if self.mock:
            voice_id = existing_voice_id or f"MockClone{user_id}{uuid.uuid4().hex[:8]}"
            logger.info("MOCK clone: user=%s name=%s voice_id=%s", user_id, voice_name, voice_id)
            return ClonedVoice(
                voice_id=voice_id,
                name=voice_name,
                status="pending",
                # 本地也生成一个占位试听文件，保证「试听→确认」这条流程可完整联调
                demo_audio_file=self._mock_demo_audio(user_id),
                available_training_times=9,
                provider="mock",
            )

        self._require_config()
        speaker_id, custom_speaker_id = self._resolve_ids(user_id, existing_voice_id)

        payload: Dict[str, Any] = {
            "speaker_id": speaker_id,
            "audio": {
                "data": base64.b64encode(audio_bytes).decode("ascii"),
                "format": audio_format,
            },
            "language": 0,  # 中文
            "extra_params": {
                "demo_text": VOLCANO_CLONE_DEMO_TEXT,
                # 家里录音底噪普遍偏大，默认开降噪
                "enable_audio_denoise": VOLCANO_CLONE_DENOISE,
            },
        }
        if custom_speaker_id:
            payload["custom_speaker_id"] = custom_speaker_id
        if reference_text:
            # 传了参考文本，服务端会比对朗读差异，差太多直接判失败
            payload["text"] = reference_text

        response = requests.post(
            VOLCANO_CLONE_API_URL,
            json=payload,
            headers={
                "Content-Type": "application/json",
                "X-Api-Key": VOLCANO_TTS_API_KEY,
                "X-Api-Request-Id": str(uuid.uuid4()),
            },
            timeout=max(TTS_REQUEST_TIMEOUT_SECONDS, 120),
        )
        logid = response.headers.get("X-Tt-Logid", "")
        body = self._parse_response(response, logid)

        status = int(body.get("status", STATUS_NOT_FOUND))
        if status == STATUS_FAILED:
            raise CloneError(self._friendly_error(body.get("code"), body.get("message", "")))
        if status == STATUS_TRAINING:
            raise CloneError("声音还在训练中，请稍等片刻后在「我的声音」里查看")
        if status not in USABLE_STATUSES:
            raise CloneError(f"复刻未成功（状态 {status}），请重新录制试试")

        effective_id = custom_speaker_id or speaker_id
        logger.info(
            "声音复刻成功 user=%s voice=%s 剩余训练次数=%s logid=%s",
            user_id, effective_id, body.get("available_training_times"), logid,
        )
        remote_demo = body.get("demo_audio", "")
        return ClonedVoice(
            voice_id=effective_id,
            name=voice_name,
            # 关键：不直接置为可用。合成一次就开始计槽位费，必须家长听过再确认。
            status="pending",
            demo_audio_file=self._cache_demo_audio(remote_demo, user_id),
            demo_audio_url=remote_demo,
            available_training_times=int(body.get("available_training_times", 0) or 0),
            created_at=str(body.get("create_time", "")),
        )

    @staticmethod
    def _mock_demo_audio(user_id: int) -> str:
        """Mock 模式的占位试听音频，让前端流程能完整跑通。"""
        from .tts_service import TtsService

        filename = f"clonedemo{user_id}{uuid.uuid4().hex[:12]}.mp3"
        path = os.path.join(TTS_DATA_DIR, filename)
        try:
            TtsService(mock=True)._mock_synthesize("这是试听音频", path)
            return filename
        except Exception as exc:
            logger.warning("生成占位试听音频失败: %s", exc)
            return ""

    @staticmethod
    def _cache_demo_audio(url: str, user_id: int) -> str:
        """把试听音频落到本地，返回文件名。

        官方的 demo_audio 链接只有 1 小时有效期。而「先试听、满意再启用」是
        我们防止误触发音色槽位费的唯一屏障——家长隔天再来时链接已死，就只能
        在「盲目确认」和「卡住」之间二选一。所以复刻成功当场就把音频存下来。
        """
        if not url:
            return ""
        try:
            response = requests.get(url, timeout=TTS_REQUEST_TIMEOUT_SECONDS)
            if response.status_code != 200 or not response.content:
                logger.warning("试听音频下载失败 status=%s", response.status_code)
                return ""
            filename = f"clonedemo{user_id}{uuid.uuid4().hex[:12]}.mp3"
            path = os.path.join(TTS_DATA_DIR, filename)
            tmp = f"{path}.part"
            with open(tmp, "wb") as target:
                target.write(response.content)
            os.replace(tmp, path)
            logger.info("试听音频已缓存 user=%s file=%s", user_id, filename)
            return filename
        except Exception as exc:
            # 下载失败不影响复刻本身，前端会回落到原始链接（1 小时内仍可用）
            logger.warning("缓存试听音频失败 user=%s: %s", user_id, exc)
            return ""

    def _resolve_ids(self, user_id: int, existing_voice_id: str):
        """返回 (speaker_id, custom_speaker_id)。

        后付费模式下 speaker_id 必须是固定字面量 "custom_speaker_id"，
        真正的名字放在 custom_speaker_id 字段里——这是官方规定的写法。
        """
        if VOLCANO_CLONE_MODE == "prepaid":
            # 预付费模式下槽位由 VoiceCloneQueue 从 voice_slots 表分配后传进来。
            # 没传说明调用方绕过了队列——绝不能随便挑一个槽位，那会把别的
            # 用户的声纹训练掉（家长听到的「妈妈的声音」变成陌生人）。
            if not existing_voice_id:
                raise CloneError(
                    "预付费模式必须由排队服务分配音色槽位后再训练，不能直接调用。"
                )
            return existing_voice_id, ""

        custom_id = existing_voice_id or self.build_custom_speaker_id(user_id)
        self.validate_speaker_id(custom_id)
        return "custom_speaker_id", custom_id

    @staticmethod
    def _parse_response(response, logid: str) -> Dict[str, Any]:
        if response.status_code != 200:
            logger.error("复刻请求失败 status=%s logid=%s body=%s",
                         response.status_code, logid, response.text[:300])
            raise CloneError(f"复刻服务返回错误（{response.status_code}），请稍后再试")
        try:
            return response.json()
        except ValueError as exc:
            raise CloneError("复刻服务返回了无法解析的内容") from exc

    @staticmethod
    def _friendly_error(code: Any, message: str) -> str:
        if str(code) == "45001109":
            return "录音内容和参考文本对不上，请照着提示文字念一遍"
        return f"复刻失败：{message or '请换个安静的环境重新录制'}"

    @staticmethod
    def _require_config() -> None:
        if not VOLCANO_TTS_API_KEY:
            raise CloneError("未配置 VOLCANO_TTS_API_KEY，无法调用声音复刻")
