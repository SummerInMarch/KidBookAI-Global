# core/safe_xml.py
# ============================================
# 不可信 XML 的安全解析入口
#
# 微信公众号推送和企业微信客服回调都是外部输入，标准库 ElementTree
# 对实体扩展（billion laughs）没有防护，恶意 payload 可打满内存。
# 这里统一收口到 defusedxml；未安装时回落标准库并告警，避免旧环境启动即崩。
# ============================================

import logging

logger = logging.getLogger(__name__)

try:
    from defusedxml.ElementTree import fromstring as _fromstring

    XML_PARSER_IS_SAFE = True
except ImportError:  # pragma: no cover - 取决于部署环境是否已安装依赖
    from xml.etree.ElementTree import fromstring as _fromstring  # noqa: S405

    XML_PARSER_IS_SAFE = False
    logger.warning(
        "未安装 defusedxml，回调 XML 解析回落到标准库，存在实体扩展 DoS 风险。"
        "请执行：pip install defusedxml"
    )


class XmlParseError(ValueError):
    """XML 无法解析或结构非法。"""


def parse_xml_to_dict(data) -> dict:
    """把微信回调的 XML 顶层子节点解析成扁平 dict。

    Args:
        data: bytes 或 str 形式的 XML 原文。

    Raises:
        XmlParseError: 内容为空、非法 XML 或实体扩展被拦截。
    """
    if not data:
        raise XmlParseError("XML 内容为空")
    try:
        root = _fromstring(data)
    except Exception as exc:  # defusedxml 的 EntitiesForbidden 等也在此拦截
        raise XmlParseError(f"XML 解析失败: {exc}") from exc
    return {child.tag: (child.text or "") for child in root}
