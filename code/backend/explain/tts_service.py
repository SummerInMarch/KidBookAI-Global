# explain/tts_service.py
# TTS 语音合成服务 — 支持 Mock、豆包语音合成 2.0、声音复刻
# ===================================================
#
# 豆包语音合成 2.0（seed-tts）走 WebSocket 二进制流式协议：
#   鉴权只需一个 API Key（X-Api-Key 请求头），没有老版的 appid/access_token/cluster。
#   二进制分帧由官方 demo 的 protocols.py 提供，本项目放在 explain/volcano_protocols.py。

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from config import (
    DATA_DIR,
    EXPLAIN_MAX_CHARS,
    MOCK_TTS,
    TTS_PROVIDER,
    TTS_REQUEST_TIMEOUT_SECONDS,
    VOLCANO_TTS_AIGC_WATERMARK,
    VOLCANO_TTS_API_KEY,
    VOLCANO_TTS_AUDIO_FORMAT,
    VOLCANO_TTS_CLONE_RESOURCE_ID,
    VOLCANO_TTS_CONTEXT_PROMPT,
    VOLCANO_TTS_EXPLICIT_LANGUAGE,
    VOLCANO_TTS_RESOURCE_ID,
    VOLCANO_TTS_SAMPLE_RATE,
    VOLCANO_TTS_SPEAKER,
    VOLCANO_TTS_SPEECH_RATE,
    VOLCANO_TTS_WS_URL,
)


logger = logging.getLogger(__name__)
TTS_DATA_DIR = os.path.join(DATA_DIR, "tts")
os.makedirs(TTS_DATA_DIR, exist_ok=True)
TTS_AUDIO_PROCESSING_VERSION = "tail-trim-v7-full-page-narration"
TTS_TAIL_TRIM_SECONDS = 0.5


@dataclass
class VoiceProfile:
    """声纹配置，保存于 User.profile 中"""
    voice_id: str          # 音色标识（通用音色名，或声音复刻得到的 speaker）
    name: str              # 展示名，如 "爸爸"、"妈妈"
    provider: str          # 供应商标识，如 "volcano"
    sample_path: str       # 录音样本本地路径
    created_at: str        # ISO 时间


class TtsService:
    """语音合成服务。

    架构分层：
      1. 注册层 — 家长录音 → 调用声音复刻 API → 返回可用的 speaker（一次性，成本高）
      2. 合成层 — 文字 + speaker → 调用 TTS API → 返回语音文件（每次使用，成本低）

    Mock 模式下所有请求直接返回占位语音。
    """

    def __init__(self, mock: Optional[bool] = None, tts_data_dir: str = None):
        # 不显式传参时跟随 .env 的 MOCK_TTS，避免代码里写死 mock=True
        self.mock = MOCK_TTS if mock is None else mock
        self.tts_data_dir = tts_data_dir or TTS_DATA_DIR
        os.makedirs(self.tts_data_dir, exist_ok=True)

    def availability_status(self) -> str:
        """给产品层的语音服务状态，不把占位音频当作真实能力。"""
        if self.mock or not VOLCANO_TTS_API_KEY:
            return "coming_soon"
        if TTS_PROVIDER != "volcano":
            return "unavailable"
        return "available"

    # ============================
    # 1. 声音复刻注册（SVIP 专用）
    # ============================

    def clone_voice(
        self,
        audio_path: str,
        voice_name: str,
        user_id: int,
        provider: str = "volcano",
    ) -> VoiceProfile:
        """上传录音样本，复刻声音，返回 VoiceProfile。"""
        if self.mock:
            voice_id = f"mock_voice_{user_id}_{voice_name}_{uuid.uuid4().hex[:8]}"
            logger.info("MOCK clone_voice: user=%s name=%s voice_id=%s", user_id, voice_name, voice_id)
            return VoiceProfile(
                voice_id=voice_id,
                name=voice_name,
                provider="mock",
                sample_path=audio_path,
                created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            )

        voice_id = self._call_clone_api(audio_path, voice_name, provider)
        return VoiceProfile(
            voice_id=voice_id,
            name=voice_name,
            provider=provider,
            sample_path=audio_path,
            created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        )

    def _call_clone_api(self, audio_path: str, voice_name: str, provider: str) -> str:
        """调用声音复刻 API，返回可用于合成的 speaker 标识。

        尚未对接：声音复刻 2.0 的上传/训练接口与语音合成不是同一套协议，
        需要单独的接口文档。对接前请保持 SVIP 声音复刻功能关闭。
        """
        raise NotImplementedError(
            "声音复刻 2.0 接口待对接：需要控制台「声音复刻」的上传与状态查询接口文档。"
            "在此之前请勿开放该功能。"
        )

    # ============================
    # 2. 语音合成
    # ============================

    def synthesize(
        self,
        text: str,
        voice_id: str = "",
        user_id: Optional[int] = None,
        max_chars: Optional[int] = EXPLAIN_MAX_CHARS,
    ) -> str:
        """将文字转为语音；max_chars=None 时保留完整输入文本。"""
        text = self._limit_text(text, max_chars=max_chars)
        if not text:
            raise ValueError("没有可合成的讲解内容")
        # 使用稳定的 sha256 摘要，避免 builtin hash() 因 PYTHONHASHSEED 随机化导致跨进程缓存失效
        text_digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        cache_key = f"tts_{TTS_AUDIO_PROCESSING_VERSION}_{user_id or 0}_{voice_id or 'default'}_{text_digest}"
        extension = "mp3" if self.mock else (VOLCANO_TTS_AUDIO_FORMAT or "mp3")
        output_path = os.path.join(self.tts_data_dir, f"{cache_key}.{extension}")

        if os.path.isfile(output_path):
            return output_path

        if self.mock:
            return self._mock_synthesize(text, output_path)

        return self._real_synthesize(text, voice_id, output_path)

    @staticmethod
    def _limit_text(text: str, max_chars: Optional[int] = EXPLAIN_MAX_CHARS) -> str:
        """压缩空白并按调用方指定的上限截断；None 表示不截断。"""
        compact = re.sub(r"\s+", " ", str(text or "")).strip()
        if max_chars is None or len(compact) <= max_chars:
            return compact
        max_chars = max(1, int(max_chars))
        boundary = max(compact.rfind(mark, 0, max_chars) for mark in "。！？；")
        if boundary >= max(12, max_chars // 2):
            return compact[:boundary + 1]
        return compact[:max_chars - 1].rstrip("，、；：: ") + "。"

    def _mock_synthesize(self, text: str, output_path: str) -> str:
        """Mock 模式：生成一个极简的占位音频文件。"""
        import wave
        import struct
        import math

        sample_rate = 8000
        duration = min(max(len(text) * 0.08, 0.5), 5.0)
        num_samples = int(sample_rate * duration)

        with wave.open(output_path, "w") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            for i in range(num_samples):
                value = int(16000 * math.sin(2 * math.pi * 440 * i / sample_rate) *
                           max(0, 1 - i / num_samples))
                wf.writeframes(struct.pack("<h", value))

        logger.info("MOCK TTS: text_len=%d output=%s", len(text), output_path)
        return output_path

    def _real_synthesize(self, text: str, voice_id: str, output_path: str) -> str:
        """调用豆包语音合成 2.0，合成整段音频并落盘。"""
        if TTS_PROVIDER != "volcano":
            raise NotImplementedError(f"暂未对接 TTS 供应商: {TTS_PROVIDER}")
        self._require_config()

        speaker = voice_id or VOLCANO_TTS_SPEAKER
        if not speaker:
            raise RuntimeError(
                "未指定音色：请在 .env 配置 VOLCANO_TTS_SPEAKER，或调用时传入 voice_id"
            )

        # Flask 处理函数是同步的，这里用 asyncio.run 桥接异步 WebSocket 会话。
        # 每次调用建立独立连接，避免跨线程复用连接带来的状态污染。
        audio = asyncio.run(self._synthesize_async(text, speaker))
        if not audio:
            raise RuntimeError("语音合成未返回任何音频数据")

        # 先写原始响应，再截去供应商常见的结尾残余音，最后原子替换。
        suffix = os.path.splitext(output_path)[1] or ".mp3"
        raw_path = f"{output_path}.{uuid.uuid4().hex[:8]}.raw{suffix}"
        trimmed_path = f"{output_path}.{uuid.uuid4().hex[:8]}.trimmed{suffix}"
        with open(raw_path, "wb") as target:
            target.write(audio)
        try:
            self._trim_audio_tail(raw_path, trimmed_path)
            os.replace(trimmed_path, output_path)
        finally:
            for path in (raw_path, trimmed_path):
                if os.path.exists(path):
                    os.remove(path)
        logger.info(
            "TTS 合成完成 speaker=%s text_len=%d bytes=%d", speaker, len(text), len(audio)
        )
        return output_path

    @staticmethod
    def _trim_audio_tail(source_path: str, output_path: str) -> None:
        """按 MP3 帧移除末尾 0.5 秒，不依赖系统级音频工具。"""
        audio = Path(source_path).read_bytes()
        trimmed = TtsService._trim_mp3_tail(audio)
        Path(output_path).write_bytes(trimmed)

    @staticmethod
    def _trim_mp3_tail(audio: bytes) -> bytes:
        """保留完整 MP3 帧，避免直接截断压缩字节造成播放异常。"""
        first_frame = TtsService._mp3_first_frame_offset(audio)
        offset = first_frame
        frames = []
        total_seconds = 0.0

        while offset + 4 <= len(audio):
            info = TtsService._mp3_frame_info(audio, offset)
            if not info:
                break
            frame_size, frame_seconds = info
            frame_end = offset + frame_size
            if frame_end > len(audio):
                break
            frames.append((offset, frame_end, frame_seconds))
            total_seconds += frame_seconds
            offset = frame_end

        # 非 MP3 或过短音频不阻塞朗读生成，直接保留原始响应。
        if not frames or total_seconds <= TTS_TAIL_TRIM_SECONDS + 0.1:
            logger.warning("TTS 音频无法安全裁剪，保留原始音频 bytes=%d", len(audio))
            return audio

        keep_seconds = total_seconds - TTS_TAIL_TRIM_SECONDS
        kept_end = first_frame
        elapsed = 0.0
        for _, frame_end, frame_seconds in frames:
            if elapsed + frame_seconds > keep_seconds:
                break
            kept_end = frame_end
            elapsed += frame_seconds

        # 至少保留一帧，确保文件仍是可播放的 MP3。
        if kept_end == first_frame:
            kept_end = frames[0][1]
        return audio[:kept_end]

    @staticmethod
    def _mp3_first_frame_offset(audio: bytes) -> int:
        """跳过可选的 ID3v2 头，返回第一个音频帧可能出现的位置。"""
        if len(audio) < 10 or audio[:3] != b"ID3":
            return 0
        tag_size = (
            ((audio[6] & 0x7F) << 21)
            | ((audio[7] & 0x7F) << 14)
            | ((audio[8] & 0x7F) << 7)
            | (audio[9] & 0x7F)
        )
        footer_size = 10 if audio[5] & 0x10 else 0
        return min(10 + tag_size + footer_size, len(audio))

    @staticmethod
    def _mp3_frame_info(audio: bytes, offset: int) -> Optional[tuple[int, float]]:
        """解析 Layer III 帧长度与时长；无效帧返回 None。"""
        header = audio[offset:offset + 4]
        if len(header) != 4 or header[0] != 0xFF or header[1] & 0xE0 != 0xE0:
            return None

        version_bits = (header[1] >> 3) & 0x03
        layer_bits = (header[1] >> 1) & 0x03
        bitrate_index = (header[2] >> 4) & 0x0F
        sample_rate_index = (header[2] >> 2) & 0x03
        if version_bits == 0x01 or layer_bits != 0x01 or bitrate_index in (0, 15) or sample_rate_index == 3:
            return None

        sample_rates = (44100, 48000, 32000)
        sample_rate = sample_rates[sample_rate_index]
        if version_bits == 0x02:  # MPEG-2
            sample_rate //= 2
        elif version_bits == 0x00:  # MPEG-2.5
            sample_rate //= 4

        if version_bits == 0x03:  # MPEG-1 Layer III
            bitrates = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
            samples_per_frame = 1152
            coefficient = 144
        else:  # MPEG-2 / 2.5 Layer III
            bitrates = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
            samples_per_frame = 576
            coefficient = 72

        padding = (header[2] >> 1) & 0x01
        frame_size = (coefficient * bitrates[bitrate_index] * 1000) // sample_rate + padding
        if frame_size <= 4:
            return None
        return frame_size, samples_per_frame / sample_rate

    @staticmethod
    def _is_cloned_speaker(speaker: str) -> bool:
        """复刻音色要走 seed-icl 模型，通用音色走 seed-tts。

        判定方式是「不在官方音色目录里就是复刻音色」，而不是看前缀：
        后付费自定义音色的 ID 由我们自己命名（如 KidBookAIuXXX），
        既不是 S_ 开头也没有统一前缀，前缀匹配会漏判。
        """
        if not speaker:
            return False
        from .voices import is_valid_voice

        if is_valid_voice(speaker):
            return False
        # 预付费槽位音色仍是 S_ 开头，一并算作复刻
        return True

    def _build_req_params(self, speaker: str) -> Dict[str, Any]:
        """组装 req_params。注意 additions 里几个开关的命名是反直觉的。"""
        additions = {
            # 名字叫 disable_*，但传 true 才是「开启过滤」，默认 false 不过滤。
            # 讲解文本由大模型生成，常含 **加粗** 和 emoji，不过滤会被逐字念出来。
            "disable_markdown_filter": True,
            "disable_emoji_filter": True,
        }
        if VOLCANO_TTS_EXPLICIT_LANGUAGE:
            additions["explicit_language"] = VOLCANO_TTS_EXPLICIT_LANGUAGE
        if VOLCANO_TTS_AIGC_WATERMARK:
            additions["aigc_watermark"] = True

        req_params: Dict[str, Any] = {
            "speaker": speaker,
            "audio_params": {
                "format": VOLCANO_TTS_AUDIO_FORMAT,
                "sample_rate": VOLCANO_TTS_SAMPLE_RATE,
                "speech_rate": VOLCANO_TTS_SPEECH_RATE,
            },
            # 当前 TTS 2.0 网关将 additions 定义为 JSON 字符串；直接传对象会被
            # Go 服务端拒绝为类型不匹配。
            "additions": json.dumps(additions, ensure_ascii=False),
        }
        # 语音指令仅通用音色支持，复刻音色传了会报错
        if VOLCANO_TTS_CONTEXT_PROMPT and not self._is_cloned_speaker(speaker):
            req_params["context_texts"] = [VOLCANO_TTS_CONTEXT_PROMPT]
        return req_params

    async def _synthesize_async(self, text: str, speaker: str) -> bytes:
        """按官方时序跑一次完整会话：建连 → 开会话 → 送文本 → 收音频 → 收尾。"""
        websockets, protocols = self._load_ws_deps()

        resource_id = (
            VOLCANO_TTS_CLONE_RESOURCE_ID
            if self._is_cloned_speaker(speaker)
            else VOLCANO_TTS_RESOURCE_ID
        )
        headers = {
            "X-Api-Key": VOLCANO_TTS_API_KEY,
            "X-Api-Resource-Id": resource_id,
            "X-Api-Connect-Id": str(uuid.uuid4()),
            # 让服务端在 SessionFinished 里回传计费字数，便于成本核算
            "X-Control-Require-Usage-Tokens-Return": "*",
        }
        base_request = {"req_params": self._build_req_params(speaker)}

        websocket = await asyncio.wait_for(
            websockets.connect(
                VOLCANO_TTS_WS_URL,
                additional_headers=headers,
                max_size=10 * 1024 * 1024,
            ),
            timeout=TTS_REQUEST_TIMEOUT_SECONDS,
        )

        audio_data = bytearray()
        try:
            await protocols.start_connection(websocket)
            await protocols.wait_for_event(
                websocket, protocols.MsgType.FullServerResponse,
                protocols.EventType.ConnectionStarted,
            )

            session_id = str(uuid.uuid4())
            start_request = json.loads(json.dumps(base_request))
            start_request["event"] = protocols.EventType.StartSession
            await protocols.start_session(
                websocket, json.dumps(start_request).encode(), session_id
            )
            await protocols.wait_for_event(
                websocket, protocols.MsgType.FullServerResponse,
                protocols.EventType.SessionStarted,
            )

            # 讲解文本是一次性成稿的，整段送出即可；
            # 官方示例逐字发送是为了演示实时流式，我们不需要那种交互延迟。
            synthesis_request = json.loads(json.dumps(base_request))
            synthesis_request["event"] = protocols.EventType.TaskRequest
            synthesis_request["req_params"]["text"] = text
            logger.info("TTS 请求发送 speaker=%s text_len=%d", speaker, len(text))
            await protocols.task_request(
                websocket, json.dumps(synthesis_request).encode(), session_id
            )
            await protocols.finish_session(websocket, session_id)

            while True:
                msg = await asyncio.wait_for(
                    protocols.receive_message(websocket),
                    timeout=TTS_REQUEST_TIMEOUT_SECONDS,
                )
                if msg.type == protocols.MsgType.AudioOnlyServer:
                    audio_data.extend(msg.payload)
                elif msg.type == protocols.MsgType.FullServerResponse:
                    if msg.event == protocols.EventType.SessionFinished:
                        self._log_usage(msg, speaker)
                        break
                    if msg.event in (
                        protocols.EventType.SessionFailed,
                        protocols.EventType.ConnectionFailed,
                    ):
                        raise RuntimeError(f"语音合成失败 event={msg.event} payload={msg.payload}")
                    # TTSSentenceStart / TTSSentenceEnd / TTSSubtitle 等中间事件跳过
                elif msg.type == protocols.MsgType.Error:
                    raise RuntimeError(f"语音合成服务错误 payload={msg.payload}")
                else:
                    raise RuntimeError(f"语音合成收到未知消息类型: {msg}")
        finally:
            try:
                await protocols.finish_connection(websocket)
                await protocols.wait_for_event(
                    websocket, protocols.MsgType.FullServerResponse,
                    protocols.EventType.ConnectionFinished,
                )
            except Exception as exc:
                # 收尾失败不影响已经拿到的音频
                logger.debug("TTS 连接收尾异常（忽略）: %s", exc)
            await websocket.close()

        return bytes(audio_data)

    @staticmethod
    def _log_usage(msg, speaker: str) -> None:
        """SessionFinished 的 payload 里带 usage.text_words（计费字数），记录便于成本核算。"""
        try:
            payload = msg.payload
            if isinstance(payload, (bytes, bytearray)):
                payload = json.loads(payload.decode("utf-8"))
            words = ((payload or {}).get("usage") or {}).get("text_words")
            if words is not None:
                logger.info("TTS 计费字数 speaker=%s text_words=%s", speaker, words)
        except Exception as exc:
            logger.debug("解析 TTS 计费信息失败（忽略）: %s", exc)

    # ============================
    # 依赖与配置校验
    # ============================

    _deps_ready = False

    @classmethod
    def _load_ws_deps(cls):
        """延迟导入 WebSocket 依赖，缺失时给出可操作的报错而不是启动即崩。"""
        try:
            import websockets
        except ImportError as exc:
            raise RuntimeError("缺少 websockets 依赖，请执行：pip install websockets") from exc
        try:
            from explain import volcano_protocols as protocols
        except ImportError as exc:
            raise RuntimeError(
                "缺少 explain/volcano_protocols.py（豆包语音 2.0 的二进制分帧实现）。"
                "请从火山引擎官方文档附件下载 protocols.py 并放到该路径。"
            ) from exc

        if not cls._deps_ready:
            # 官方 protocols 对每一帧都打 INFO 日志，一段讲解几十个音频帧会淹没日志。
            # 压到 WARNING，排查问题时再单独调回 DEBUG。
            logging.getLogger(protocols.__name__).setLevel(logging.WARNING)
            cls._deps_ready = True
        return websockets, protocols

    @staticmethod
    def _require_config() -> None:
        if not VOLCANO_TTS_API_KEY:
            raise RuntimeError(
                "未配置 VOLCANO_TTS_API_KEY。请在 .env 填写语音控制台的 API Key 后重启。"
            )
