# explain/asr_protocol.py
# ============================================================
# 流式语音识别（sauc）二进制分帧协议
#
# 注意：这套协议和语音合成 2.0 的 volcano_protocols 是**两套不同的东西**。
# TTS 用 EventType 驱动会话（StartConnection/StartSession/TaskRequest）；
# ASR 没有事件，靠 message type + flags + sequence 驱动：
#     full client request(配置 JSON) → audio only request(音频，末包打负包标记)
#     → full server response(识别结果)
#
# 帧结构（整数一律大端）：
#   byte0: 协议版本(4bit) | header size(4bit，单位 4 字节)
#   byte1: message type(4bit) | flags(4bit)
#   byte2: 序列化方式(4bit) | 压缩方式(4bit)
#   byte3: reserved
#   [sequence 4B —— 仅当 flags 表示带序号]
#   payload size 4B | payload
# 错误帧例外：header 之后是 error code 4B + message size 4B + message
# ============================================================

import gzip
import json
import struct
from dataclasses import dataclass
from typing import Any, Optional

PROTOCOL_VERSION = 0b0001
HEADER_SIZE_UNITS = 0b0001  # 1 × 4 = 4 字节

# message type
FULL_CLIENT_REQUEST = 0b0001
AUDIO_ONLY_CLIENT = 0b0010
FULL_SERVER_RESPONSE = 0b1001
SERVER_ERROR = 0b1111

# message type specific flags
FLAG_NO_SEQUENCE = 0b0000
FLAG_POSITIVE_SEQUENCE = 0b0001
FLAG_LAST_NO_SEQUENCE = 0b0010   # 末包（负包），不带序号
FLAG_NEGATIVE_SEQUENCE = 0b0011  # 末包且带负序号

# serialization
SERIALIZATION_RAW = 0b0000
SERIALIZATION_JSON = 0b0001

# compression
COMPRESSION_NONE = 0b0000
COMPRESSION_GZIP = 0b0001


class AsrProtocolError(RuntimeError):
    """服务端返回错误帧，或帧结构无法解析。"""

    def __init__(self, message: str, code: Optional[int] = None):
        super().__init__(message)
        self.code = code


@dataclass
class ServerFrame:
    message_type: int
    flags: int
    sequence: Optional[int]
    payload: Any

    @property
    def is_last(self) -> bool:
        """末包标记：服务端用它表示这是最终识别结果。"""
        return self.flags in (FLAG_LAST_NO_SEQUENCE, FLAG_NEGATIVE_SEQUENCE)


def build_frame(
    message_type: int,
    flags: int,
    payload: bytes,
    serialization: int = SERIALIZATION_JSON,
    compression: int = COMPRESSION_GZIP,
) -> bytes:
    """组装上行帧。压缩后再算 payload size —— 长度描述的是压缩后的字节数。"""
    if compression == COMPRESSION_GZIP:
        payload = gzip.compress(payload)
    header = bytes([
        (PROTOCOL_VERSION << 4) | HEADER_SIZE_UNITS,
        (message_type << 4) | flags,
        (serialization << 4) | compression,
        0x00,
    ])
    return header + struct.pack(">I", len(payload)) + payload


def build_config_frame(config: dict) -> bytes:
    return build_frame(
        FULL_CLIENT_REQUEST,
        FLAG_NO_SEQUENCE,
        json.dumps(config, ensure_ascii=False).encode("utf-8"),
        SERIALIZATION_JSON,
        COMPRESSION_GZIP,
    )


def build_audio_frame(chunk: bytes, is_last: bool) -> bytes:
    """音频帧的 payload 是裸字节，序列化方式必须是 raw。"""
    return build_frame(
        AUDIO_ONLY_CLIENT,
        FLAG_LAST_NO_SEQUENCE if is_last else FLAG_NO_SEQUENCE,
        chunk,
        SERIALIZATION_RAW,
        COMPRESSION_GZIP,
    )


def parse_frame(data: bytes) -> ServerFrame:
    """解析下行帧。错误帧直接抛 AsrProtocolError，带上服务端错误码。"""
    if len(data) < 4:
        raise AsrProtocolError(f"响应帧过短：{len(data)} 字节")

    header_size = (data[0] & 0x0F) * 4
    message_type = data[1] >> 4
    flags = data[1] & 0x0F
    serialization = data[2] >> 4
    compression = data[2] & 0x0F
    offset = header_size

    if message_type == SERVER_ERROR:
        code = struct.unpack(">I", data[offset:offset + 4])[0]
        offset += 4
        size = struct.unpack(">I", data[offset:offset + 4])[0]
        offset += 4
        raw = data[offset:offset + size]
        if compression == COMPRESSION_GZIP:
            raw = gzip.decompress(raw)
        raise AsrProtocolError(raw.decode("utf-8", "ignore"), code=code)

    sequence = None
    if flags in (FLAG_POSITIVE_SEQUENCE, FLAG_NEGATIVE_SEQUENCE):
        sequence = struct.unpack(">i", data[offset:offset + 4])[0]
        offset += 4

    payload: Any = b""
    if len(data) >= offset + 4:
        size = struct.unpack(">I", data[offset:offset + 4])[0]
        offset += 4
        raw = data[offset:offset + size]
        if compression == COMPRESSION_GZIP and raw:
            raw = gzip.decompress(raw)
        if serialization == SERIALIZATION_JSON and raw:
            payload = json.loads(raw.decode("utf-8"))
        else:
            payload = raw

    return ServerFrame(message_type, flags, sequence, payload)
