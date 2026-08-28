# explain/voices.py
# ============================================================
# 可供用户选择的讲解音色目录（豆包语音合成 2.0）
#
# speaker 值来自火山引擎控制台「音色库」，改动前请先在控制台确认音色仍可用。
#
# 只收录通用音色。动画 IP 角色音色（熊二、樱桃丸子等）商用需要额外的 IP 授权，
# 本产品是付费服务，未取得授权前不纳入目录。
# ============================================================

from typing import Any, Dict, List, Optional


# 默认音色：控制台标注为「儿童绘本」，最贴合本产品场景
DEFAULT_VOICE = "zh_female_xiaoxue_uranus_bigtts"


VOICE_CATALOG: List[Dict[str, Any]] = [
    {
        "id": "zh_female_xiaoxue_uranus_bigtts",
        "name": "小雪姐姐 · 绘本朗读",
        "gender": "female",
        "description": "温和清晰，适合日常绘本朗读",
        "recommended": True,
    },
    {
        "id": "zh_female_wenroumama_uranus_bigtts",
        "name": "晚安妈妈 · 睡前故事",
        "gender": "female",
        "description": "亲切柔和，适合安静的睡前时光",
        "recommended": True,
    },
    {
        "id": "zh_female_kefunvsheng_uranus_bigtts",
        "name": "暖暖姐姐 · 温馨陪读",
        "gender": "female",
        "description": "明亮温暖，适合亲子共读",
        "recommended": False,
    },
    {
        "id": "zh_female_qiaopinv_uranus_bigtts",
        "name": "活力姐姐 · 趣味故事",
        "gender": "female",
        "description": "活泼灵动，适合轻松有趣的故事",
        "recommended": False,
    },
    {
        "id": "zh_male_linjiananhai_uranus_bigtts",
        "name": "阳光哥哥 · 冒险故事",
        "gender": "male",
        "description": "清朗自然，适合勇气与冒险主题",
        "recommended": False,
    },
    {
        "id": "zh_male_ruyaqingnian_uranus_bigtts",
        "name": "知识哥哥 · 科普时间",
        "gender": "male",
        "description": "沉稳清楚，适合知识与发现主题",
        "recommended": False,
    },
    {
        "id": "zh_female_popo_uranus_bigtts",
        "name": "故事奶奶 · 经典童话",
        "gender": "female",
        "description": "慈祥温暖，适合经典童话和民间故事",
        "recommended": False,
    },
]


_VOICE_INDEX = {voice["id"]: voice for voice in VOICE_CATALOG}


def list_voices() -> List[Dict[str, Any]]:
    """返回音色列表，供前端渲染选择器。"""
    return [dict(voice) for voice in VOICE_CATALOG]


def is_valid_voice(voice_id: str) -> bool:
    return voice_id in _VOICE_INDEX


def get_voice(voice_id: str) -> Optional[Dict[str, Any]]:
    voice = _VOICE_INDEX.get(voice_id)
    return dict(voice) if voice else None


def resolve_voice(voice_id: str, fallback: str = "") -> str:
    """把用户选择的音色收敛到白名单内。

    voice_id 来自客户端，直接透传给 TTS 会让用户能指定任意音色
    （包括未授权的付费音色），这里强制校验。
    复刻音色（S_ 前缀）不在目录里，由调用方单独判断。
    """
    if is_valid_voice(voice_id):
        return voice_id
    if fallback and is_valid_voice(fallback):
        return fallback
    return DEFAULT_VOICE
