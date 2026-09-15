"""Validation and safety helpers for AI Academy educational storybooks."""

import re
import uuid
from typing import Any, Mapping


EDUCATION_AGE_BANDS = {"3-5", "6-8", "9-12"}
EDUCATION_LANGUAGES = {"en-us", "en-gb", "en-au", "zh", "bilingual"}

_HIGH_RISK_PATTERNS = (
    r"(?:diagnos(?:e|is)|treat(?:ment)?|prescription|dosage|suicid(?:e|al)|self[-\s]?harm|mental\s+(?:illness|disorder)|"
    r"诊断|确诊|治疗|处方|用药|药量|自杀|自残|精神疾病|心理疾病)",
    r"(?:make|build|create|homemade|instructions?|tutorial|recipe).{0,24}(?:bomb|explosive|weapon|gun|poison)|"
    r"(?:lockpicking|theft|fraud|criminal\s+tutorial|制毒|炸弹|爆炸物|枪支|开锁|盗窃|诈骗|违法|犯罪教程)",
    r"(?:high[-\s]?voltage|electric\s+shock\s+experiment|ingest|swallow|mix(?:ing)?\s+bleach|dangerous\s+chemical|"
    r"高压电|触电实验|吞服|混合漂白剂|危险化学|自制武器)",
)
_SCRIPT_RISK_PATTERN = re.compile("|".join(_HIGH_RISK_PATTERNS), re.IGNORECASE)
_AGE_INAPPROPRIATE_PATTERN = re.compile(
    r"(?:pornograph(?:y|ic)|explicit\s+sex|sexual\s+act|adult\s+video|hard\s+drugs?|gambling|"
    r"graphic\s+(?:murder|killing|violence)|色情|性行为|裸体|成人视频|毒品|赌博|酗酒|吸毒|血腥杀戮)",
    re.IGNORECASE,
)


class EducationSafetyError(ValueError):
    """The educational request or generated content is not safe to continue."""

    def __init__(self, message: str, reference_id: str = ""):
        super().__init__(message)
        self.reference_id = reference_id


_PROFILE_FIELDS = {
    "name": 80,
    "age": 24,
    "gender": 24,
    "character_pronouns": 24,
    "personality": 160,
    "hobbies": 160,
    "favorite_animal": 120,
    "recent_experience": 240,
    "mood": 80,
    "story_theme": 160,
    "cultural_setting": 160,
    "topics_to_avoid": 240,
}
_PROMPT_INJECTION_PATTERN = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions?|"
    r"system\s*prompt|developer\s*message|assistant\s*:|"
    r"忽略(?:之前|以上|所有)?(?:指令|规则)|系统提示|开发者消息|"
    r"无视(?:之前|以上)?(?:指令|规则))",
    re.IGNORECASE,
)


def _clean_profile_text(value: Any, limit: int) -> str:
    """Keep server-loaded child profile text factual and bounded."""
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(value or ""))
    text = _PROMPT_INJECTION_PATTERN.sub("", text)
    return re.sub(r"\s+", " ", text).strip()[:limit]


def sanitize_child_profile(child: Mapping[str, Any] | None) -> dict[str, str]:
    """Whitelist child fields before they enter an education prompt."""
    child = child if isinstance(child, Mapping) else {}
    profile = child.get("profile") if isinstance(child.get("profile"), Mapping) else {}
    cleaned = {
        "name": _clean_profile_text(child.get("name"), _PROFILE_FIELDS["name"]),
        "age": _clean_profile_text(child.get("age"), _PROFILE_FIELDS["age"]),
        "gender": _clean_profile_text(child.get("gender"), _PROFILE_FIELDS["gender"]),
    }
    for field in (
        "character_pronouns",
        "personality",
        "hobbies",
        "favorite_animal",
        "recent_experience",
        "mood",
        "story_theme",
        "cultural_setting",
        "topics_to_avoid",
    ):
        cleaned[field] = _clean_profile_text(profile.get(field), _PROFILE_FIELDS[field])
    return cleaned


def normalize_education_config(value: Any) -> dict[str, Any]:
    """Normalize an AI Academy request and reject deterministic high-risk topics."""
    raw = value if isinstance(value, Mapping) else {}
    knowledge_point = re.sub(r"\s+", " ", str(raw.get("knowledge_point", "") or "")).strip()
    age_band = str(raw.get("age_band", "") or "").strip()
    language = str(raw.get("language", "en-us") or "en-us").strip().lower()
    language = {"en": "en-us", "en_us": "en-us", "zh-cn": "zh"}.get(language, language)
    if not knowledge_point:
        raise EducationSafetyError("Please enter a topic or question to explore.")
    if len(knowledge_point) > 240:
        raise EducationSafetyError("The learning topic must be 240 characters or fewer.")
    if age_band not in EDUCATION_AGE_BANDS:
        raise EducationSafetyError("Please select an age range: 3–5, 6–8, or 9–12.")
    if language not in EDUCATION_LANGUAGES:
        raise EducationSafetyError("Please select a supported storybook language.")
    if _SCRIPT_RISK_PATTERN.search(knowledge_point):
        raise EducationSafetyError(
            "This topic may involve diagnosis, illegal activity, or dangerous instructions and cannot be made into a children's storybook."
        )
    return {
        "knowledge_point": knowledge_point,
        "age_band": age_band,
        "language": language,
        "uses_child_profile": bool(raw.get("uses_child_profile")),
    }


def review_education_draft(
    education: Mapping[str, Any],
    child_profile: Mapping[str, Any] | None,
    reviewer,
) -> tuple[dict[str, Any], dict[str, str], str]:
    """Run a fail-closed safety review before an education order is created."""
    normalized = normalize_education_config(education)
    page_count, reason = fallback_page_recommendation(
        normalized["knowledge_point"], normalized["age_band"]
    )
    normalized["recommended_page_count"] = page_count
    normalized["recommendation_reason"] = reason
    cleaned_profile = sanitize_child_profile(child_profile)
    reference_id = f"edu-{uuid.uuid4().hex[:12]}"
    review_fields = {
        "book_title": f"Educational storybook: {normalized['knowledge_point']}",
        "other_info": normalized["knowledge_point"],
        "child_name": cleaned_profile["name"],
        "child_age": cleaned_profile["age"],
        "child_gender": cleaned_profile["gender"],
        "child_personality": cleaned_profile["personality"],
        "child_hobbies": cleaned_profile["hobbies"],
        "favorite_animal": cleaned_profile["favorite_animal"],
        "recent_experience": cleaned_profile["recent_experience"],
        "mood": cleaned_profile["mood"],
        "story_theme": cleaned_profile["story_theme"],
    }
    try:
        result = reviewer(review_fields, source="education_order")
    except Exception as exc:
        raise EducationSafetyError(
            "The content safety review is temporarily unavailable. Please try again later.",
            reference_id,
        ) from exc
    if not isinstance(result, Mapping) or result.get("allowed") is not True:
        message = "Please adjust the topic and try again."
        if isinstance(result, Mapping) and result.get("risk_level") == "unavailable":
            message = "The content safety review is temporarily unavailable. Please try again later."
        raise EducationSafetyError(message, reference_id)
    return normalized, cleaned_profile, reference_id


def fallback_page_recommendation(knowledge_point: str, age_band: str) -> tuple[int, str]:
    """Return a local advisory recommendation when the AI adviser is unavailable."""
    text = str(knowledge_point or "")
    if age_band == "9-12" or len(text) >= 80:
        return 32, "This topic benefits from more examples, comparisons, and reflection, so 32 pages may work best."
    if age_band == "6-8" or len(text) >= 32:
        return 20, "This topic is well suited to a complete discovery journey across 20 pages."
    return 12, "A focused 12-page story is a good starting point for this question."


def validate_education_script(script: str, education: Mapping[str, Any], scene_count: int) -> list[str]:
    """Check structure, topic focus, and obvious child-safety problems."""
    text = str(script or "").strip()
    knowledge_point = str(education.get("knowledge_point", "") or "").strip()
    issues: list[str] = []
    if not text.startswith("【绘本标题】"):
        issues.append("The storybook title is missing.")
    for number in range(1, int(scene_count) + 1):
        for label in ("场景", "标题", "画面", "文字"):
            if not re.search(rf"【{label}\s*{number}】\s*\S+", text):
                issues.append(f"Page {number} is missing a required section.")
                break
    if knowledge_point and knowledge_point.casefold() not in text.casefold():
        issues.append("The script does not clearly return to the selected learning topic.")
    if _SCRIPT_RISK_PATTERN.search(text):
        issues.append("The script contains dangerous or diagnostic instructions.")
    if _AGE_INAPPROPRIATE_PATTERN.search(text):
        issues.append("The script contains clearly age-inappropriate content.")
    return issues
