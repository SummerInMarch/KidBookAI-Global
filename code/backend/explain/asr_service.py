# explain/asr_service.py
# ============================================================
# 语音识别（流式语音识别 2.0 / sauc）—— 「按住说话」提问用
#
# 选用 bigmodel_nostream（流式输入模式）而非双向流式：
# 按住说话是一次性短录音，我们不需要边说边上屏，而 nostream 在末包后
# 一次性返回，准确率更高（官方：平均 5s 音频可在 300~400ms 内返回）。
#
# 音频统一走 pcm（16kHz / 16bit / 单声道）。浏览器 MediaRecorder 产出的
# webm/opus 不在服务端支持的格式内（仅 pcm/wav/ogg/mp3），所以前端用
# Web Audio 直接采集 PCM 上传，避免服务端再引 ffmpeg 转码。
# ============================================================

import asyncio
import logging
import uuid
from typing import Any, Dict, List, Optional

from config import (
    ASR_MAX_AUDIO_BYTES,
    MOCK_ASR,
    TTS_REQUEST_TIMEOUT_SECONDS,
    VOLCANO_ASR_RESOURCE_ID,
    VOLCANO_ASR_WS_URL,
    VOLCANO_TTS_API_KEY,
)
from .asr_protocol import (
    AsrProtocolError,
    build_audio_frame,
    build_config_frame,
    parse_frame,
)

logger = logging.getLogger(__name__)

# 16kHz / 16bit / 单声道下 200ms 的字节数。官方建议单包 100~200ms，
# 过大过小都影响性能，200ms 是双向流式的最优值。
PCM_SAMPLE_RATE = 16000
PCM_CHUNK_BYTES = int(PCM_SAMPLE_RATE * 0.2) * 2


class AsrError(RuntimeError):
    """识别失败，消息可直接展示给用户。"""


class AsrService:
    """把一段录音转成文字。"""

    def __init__(self, mock: Optional[bool] = None):
        self.mock = MOCK_ASR if mock is None else mock

    def availability_status(self) -> str:
        """模拟识别不能替代真实结果，网页端应提示功能尚未开放。"""
        if self.mock or not VOLCANO_TTS_API_KEY or not VOLCANO_ASR_RESOURCE_ID or not VOLCANO_ASR_WS_URL:
            return "coming_soon"
        return "available"

    def transcribe(self, audio_bytes: bytes, audio_format: str = "pcm") -> str:
        if not audio_bytes:
            raise AsrError("录音内容为空，请重新按住说话")
        if len(audio_bytes) > ASR_MAX_AUDIO_BYTES:
            raise AsrError("录音太长了，请说得简短一些")

        if self.mock:
            logger.info("MOCK ASR: bytes=%d format=%s", len(audio_bytes), audio_format)
            return "这幅画里发生了什么呀？"

        self._require_config()
        try:
            return asyncio.run(self._transcribe_async(audio_bytes, audio_format))
        except AsrError:
            raise
        except AsrProtocolError as exc:
            logger.error("ASR 服务端错误 code=%s: %s", exc.code, exc)
            raise AsrError(self._friendly_error(exc)) from exc
        except Exception as exc:
            logger.exception("语音识别失败")
            raise AsrError("没有听清，请再说一次") from exc

    @staticmethod
    def _friendly_error(exc: AsrProtocolError) -> str:
        """把服务端错误码翻译成家长能看懂的话。"""
        return {
            45000001: "录音参数有问题，请重试",
            45000002: "没有录到声音，请靠近麦克风再说一次",
            45000081: "网络有点慢，请再说一次",
            45000151: "录音格式不支持",
            55000031: "识别服务繁忙，请稍后再试",
        }.get(exc.code or 0, "识别暂时不可用，请稍后再试")

    def _build_config(self, audio_format: str) -> Dict[str, Any]:
        return {
            "user": {"uid": "kidbookai"},
            "audio": {
                "format": audio_format,
                "rate": PCM_SAMPLE_RATE,
                "bits": 16,
                "channel": 1,
                "language": "zh-CN",
            },
            "request": {
                "model_name": "bigmodel",
                # 孩子提问是自然口语，开顺滑去掉「呃、那个」这类口头禅
                "enable_ddc": True,
                "enable_punc": True,
                "enable_itn": True,
            },
        }

    async def _transcribe_async(self, audio_bytes: bytes, audio_format: str) -> str:
        websockets = self._load_websockets()

        headers = {
            "X-Api-Key": VOLCANO_TTS_API_KEY,
            "X-Api-Resource-Id": VOLCANO_ASR_RESOURCE_ID,
            "X-Api-Request-Id": str(uuid.uuid4()),
            "X-Api-Connect-Id": str(uuid.uuid4()),
            "X-Api-Sequence": "-1",
        }

        websocket = await asyncio.wait_for(
            websockets.connect(
                VOLCANO_ASR_WS_URL, additional_headers=headers, max_size=10 * 1024 * 1024
            ),
            timeout=TTS_REQUEST_TIMEOUT_SECONDS,
        )
        # logid 是排查线上问题唯一的线索，握手成功就记下来
        try:
            logid = websocket.response.headers.get("X-Tt-Logid", "")
            if logid:
                logger.info("ASR 会话建立 logid=%s", logid)
        except Exception:
            pass

        try:
            await websocket.send(build_config_frame(self._build_config(audio_format)))
            await self._recv(websocket)  # 配置帧的 ack

            chunks = self._split(audio_bytes)
            text = ""
            for index, chunk in enumerate(chunks):
                is_last = index == len(chunks) - 1
                await websocket.send(build_audio_frame(chunk, is_last))
                frame = await self._recv(websocket)
                parsed = self._extract_text(frame.payload)
                if parsed:
                    # 默认全量返回，后到的结果覆盖先前的
                    text = parsed
                if frame.is_last:
                    break
            return text.strip()
        finally:
            await websocket.close()

    async def _recv(self, websocket):
        data = await asyncio.wait_for(
            websocket.recv(), timeout=TTS_REQUEST_TIMEOUT_SECONDS
        )
        if isinstance(data, str):
            raise AsrError(f"识别服务返回了非预期的文本消息: {data[:200]}")
        return parse_frame(data)

    @staticmethod
    def _split(audio_bytes: bytes) -> List[bytes]:
        chunks = [
            audio_bytes[i:i + PCM_CHUNK_BYTES]
            for i in range(0, len(audio_bytes), PCM_CHUNK_BYTES)
        ]
        return chunks or [b""]

    @staticmethod
    def _extract_text(payload: Any) -> str:
        """识别文本在 result.text。中间包可能没有 result，取不到就返回空串。"""
        if not isinstance(payload, dict):
            return ""
        result = payload.get("result")
        if isinstance(result, dict) and result.get("text"):
            return str(result["text"])
        # 部分版本 result 是 list
        if isinstance(result, list) and result:
            first = result[0]
            if isinstance(first, dict) and first.get("text"):
                return str(first["text"])
        return ""

    @staticmethod
    def _load_websockets():
        try:
            import websockets
        except ImportError as exc:
            raise AsrError("缺少 websockets 依赖，请执行：pip install websockets") from exc
        return websockets

    @staticmethod
    def _require_config() -> None:
        missing = [
            name for name, value in (
                ("VOLCANO_TTS_API_KEY", VOLCANO_TTS_API_KEY),
                ("VOLCANO_ASR_RESOURCE_ID", VOLCANO_ASR_RESOURCE_ID),
                ("VOLCANO_ASR_WS_URL", VOLCANO_ASR_WS_URL),
            ) if not value
        ]
        if missing:
            raise AsrError(
                "语音识别配置不完整：" + "、".join(missing) + "。请在 .env 填写后重启。"
            )
