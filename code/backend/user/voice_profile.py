# user/voice_profile.py
# ============================================================
# 用户音色偏好与复刻音色的读写
#
# 网页端和小程序端共用同一套规则。此前两端各写各的（小程序读
# profile["voice_samples"]，网页读 profile["cloned_voice"]），
# 结果是同一个用户在两端听到不同的声音。统一收口到这里。
# ============================================================

import json
import logging
from typing import Any, Dict, Optional

from explain.voices import DEFAULT_VOICE, resolve_voice

logger = logging.getLogger(__name__)

PROFILE_VOICE_KEY = "explain_voice"
PROFILE_CLONE_KEY = "cloned_voice"


def read_profile(user: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """解析用户 profile，坏数据一律当空字典。

    两种输入都要支持：
      - db.get_user() 的返回值：datastore._as_dict 已把 profile_json 解析并改名为 profile
      - 直接传 ORM 行的 {"profile_json": "..."}：仍是未解析的 JSON 字符串
    只认其中一种会静默拿到空 profile，用户的音色设置就像没保存过一样。
    """
    if not user:
        return {}
    parsed = user.get("profile")
    if isinstance(parsed, dict):
        return parsed
    try:
        loaded = json.loads(user.get("profile_json") or "{}")
        return loaded if isinstance(loaded, dict) else {}
    except (ValueError, TypeError):
        return {}


def get_cloned_voice(db, user_id: int) -> Dict[str, Any]:
    try:
        return read_profile(db.get_user(user_id)).get(PROFILE_CLONE_KEY) or {}
    except Exception:
        return {}


def save_cloned_voice(db, user_id: int, voice: Dict[str, Any]) -> None:
    from core.datastore import User

    with db.session_scope() as session:
        row = session.get(User, int(user_id))
        if not row:
            raise KeyError("user not found")
        profile = read_profile({"profile_json": row.profile_json})
        profile[PROFILE_CLONE_KEY] = voice
        row.profile_json = json.dumps(profile, ensure_ascii=False)


def save_explain_voice(db, user_id: int, voice_id: str) -> None:
    from core.datastore import User

    with db.session_scope() as session:
        row = session.get(User, int(user_id))
        if not row:
            raise KeyError("user not found")
        profile = read_profile({"profile_json": row.profile_json})
        profile[PROFILE_VOICE_KEY] = voice_id
        row.profile_json = json.dumps(profile, ensure_ascii=False)


def with_demo_url(voice: Dict[str, Any], audio_url_prefix: str) -> Dict[str, Any]:
    """补上试听音频的可访问地址。

    官方 demo_audio 链接只有 1 小时有效，所以优先用本地缓存文件，
    缓存缺失才回落原始链接。两端的音频路由前缀不同，由调用方传入。
    """
    if not voice:
        return voice
    voice = dict(voice)
    filename = voice.get("demo_audio_file", "")
    if filename:
        voice["demo_playback_url"] = f"{audio_url_prefix.rstrip('/')}/{filename}"
    else:
        voice["demo_playback_url"] = voice.get("demo_audio_url", "")
    return voice


def get_explain_voice(db, entitlements, user_id: int) -> str:
    """决定讲解使用哪个音色。

    优先级：已确认启用的复刻音色 → 用户选择的通用音色 → 默认童声。
    复刻音色必须同时满足「有 voice_clone 权益」和「status == active」，
    后者是家长试听确认的标记，未确认前不能拿去合成。
    """
    try:
        profile = read_profile(db.get_user(user_id))
    except Exception:
        return DEFAULT_VOICE

    requested_voice = str(profile.get(PROFILE_VOICE_KEY) or "")
    if entitlements.has(user_id, "voice_clone"):
        cloned = profile.get(PROFILE_CLONE_KEY) or {}
        if (
            isinstance(cloned, dict)
            and cloned.get("status") == "active"
            and cloned.get("voice_id")
            and requested_voice == cloned.get("voice_id")
        ):
            return cloned["voice_id"]

    return resolve_voice(requested_voice, DEFAULT_VOICE)
