import base64
import hashlib
import hmac
import os
import struct
from typing import Tuple

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


class WeComCallbackCrypto:
    """企业微信回调验签与AES-CBC解密，兼容URL验证和微信客服事件通知。"""

    def __init__(self, token: str, encoding_aes_key: str, corp_id: str):
        if not token or token == "*":
            raise RuntimeError("WECOM_TOKEN 未配置")
        if not encoding_aes_key or encoding_aes_key == "*":
            raise RuntimeError("WECOM_ENCODING_AES_KEY 未配置")
        self.token = token
        self.corp_id = corp_id
        try:
            self.key = base64.b64decode(encoding_aes_key + "=")
        except Exception as exc:
            raise ValueError("WECOM_ENCODING_AES_KEY 格式错误") from exc
        if len(self.key) != 32:
            raise ValueError("WECOM_ENCODING_AES_KEY 解码后必须为32字节")

    def verify_and_decrypt(self, signature: str, timestamp: str, nonce: str, encrypted: str) -> str:
        expected = self.signature(timestamp, nonce, encrypted)
        if not signature or not hmac.compare_digest(expected, signature):
            raise PermissionError("企业微信回调签名校验失败")
        return self.decrypt(encrypted)

    def signature(self, timestamp: str, nonce: str, encrypted: str) -> str:
        parts = sorted([self.token, timestamp, nonce, encrypted])
        return hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()

    def decrypt(self, encrypted: str) -> str:
        ciphertext = base64.b64decode(encrypted)
        decryptor = Cipher(algorithms.AES(self.key), modes.CBC(self.key[:16])).decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        plain = self._unpad(padded)
        if len(plain) < 20:
            raise ValueError("企业微信回调密文长度异常")
        message_length = struct.unpack("!I", plain[16:20])[0]
        message = plain[20 : 20 + message_length]
        receiver = plain[20 + message_length :].decode("utf-8")
        if self.corp_id and self.corp_id != "*" and receiver != self.corp_id:
            raise PermissionError("企业微信回调CorpID不匹配")
        return message.decode("utf-8")

    def encrypt(self, message: str, nonce: str, timestamp: str) -> Tuple[str, str]:
        message_bytes = message.encode("utf-8")
        receiver = self.corp_id.encode("utf-8")
        plain = os.urandom(16) + struct.pack("!I", len(message_bytes)) + message_bytes + receiver
        encryptor = Cipher(algorithms.AES(self.key), modes.CBC(self.key[:16])).encryptor()
        encrypted = base64.b64encode(encryptor.update(self._pad(plain)) + encryptor.finalize()).decode("ascii")
        return encrypted, self.signature(timestamp, nonce, encrypted)

    @staticmethod
    def _pad(value: bytes) -> bytes:
        block_size = 32
        padding_size = block_size - (len(value) % block_size)
        return value + bytes([padding_size]) * padding_size

    @staticmethod
    def _unpad(value: bytes) -> bytes:
        if not value:
            raise ValueError("空密文")
        padding_size = value[-1]
        if padding_size < 1 or padding_size > 32:
            raise ValueError("企业微信回调填充无效")
        if value[-padding_size:] != bytes([padding_size]) * padding_size:
            raise ValueError("企业微信回调填充校验失败")
        return value[:-padding_size]
