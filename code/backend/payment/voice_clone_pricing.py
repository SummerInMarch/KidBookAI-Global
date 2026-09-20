"""声音复刻加购的定价规则。"""

import os
from dataclasses import dataclass
from typing import Optional


VOICE_CLONE_PRODUCT_CODE = "voice_clone_slot"
VOICE_CLONE_BASE_CENTS = max(
    1,
    int(os.environ.get("PRICE_VOICE_CLONE_CENTS", "26900")),
)
VOICE_CLONE_USD_BASE_CENTS = max(
    1,
    int(os.environ.get("PRICE_USD_VOICE_CLONE_CENTS", "10")),
)
SVIP_CLONE_DISCOUNT_OPTIONS = (
    (9000, "9折"),
    (8000, "8折"),
    (7000, "7折"),
)


@dataclass(frozen=True)
class VoiceCloneOffer:
    amount_cents: int
    discount_bps: int
    discount_label: str


def is_voice_clone_product(product_code: str) -> bool:
    return str(product_code or "") == VOICE_CLONE_PRODUCT_CODE


def voice_clone_offer(
    level: str, discount_bps: Optional[int] = None, currency: str = "CNY"
) -> VoiceCloneOffer:
    """返回有效会员可购买的声音复刻报价。

    VIP 固定原价；人民币渠道的 SVIP 可使用一张 9/8/7 折优惠券，海外 USD 测试价不叠加折扣。
    优惠券由服务端签发，调用方不能自行指定一个未抽到的折扣。
    """
    level = str(level or "normal")
    base_amount_cents = (
        VOICE_CLONE_USD_BASE_CENTS
        if str(currency or "CNY").upper() == "USD"
        else VOICE_CLONE_BASE_CENTS
    )
    if level not in {"vip", "svip"}:
        raise ValueError("声音复刻仅限有效 VIP 或 SVIP 购买")

    if currency == "USD" and base_amount_cents == 10:
        # 海外统一测试价不再叠加 SVIP 折扣，确保实际支付仍为 $0.10。
        return VoiceCloneOffer(base_amount_cents, 10000, "统一测试价")

    if level == "vip":
        return VoiceCloneOffer(base_amount_cents, 10000, "VIP 固定价")

    if discount_bps is None:
        return VoiceCloneOffer(base_amount_cents, 10000, "SVIP 专属优惠待抽取")
    labels = dict(SVIP_CLONE_DISCOUNT_OPTIONS)
    if int(discount_bps) not in labels:
        raise ValueError("SVIP 优惠无效，请重新抽取")
    amount = (base_amount_cents * int(discount_bps) + 5000) // 10000
    return VoiceCloneOffer(amount, int(discount_bps), labels[int(discount_bps)])
