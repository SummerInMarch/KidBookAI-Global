"""网页和小程序共用的绘本创作字段契约。"""

from typing import Any, Mapping


# 这些字段会进入订单草稿，并在支付后提供给绘本生成服务。
CREATION_STORY_FIELDS = (
    "child_personality",
    "child_hobbies",
    "favorite_animal",
    "recent_experience",
    "mood",
    "upcoming",
    "story_theme",
    "family_members",
    "special_wish",
    "other_info",
    "cultural_setting",
    "topics_to_avoid",
)

CREATION_STORY_FIELD_LIMITS = {
    "child_personality": 300,
    "cultural_setting": 160,
    "topics_to_avoid": 300,
    **{field: 500 for field in CREATION_STORY_FIELDS if field not in {"child_personality", "cultural_setting", "topics_to_avoid"}},
}


def normalize_creation_story_fields(values: Mapping[str, Any]) -> dict[str, str]:
    """清洗可选创作素材，确保两个端写入相同、有限长度的草稿字段。"""
    return {
        field: str(values.get(field, "") or "").strip()[:CREATION_STORY_FIELD_LIMITS[field]]
        for field in CREATION_STORY_FIELDS
    }
