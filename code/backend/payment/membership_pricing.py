# payment/membership_pricing.py
# ============================================================
# 会员（VIP / SVIP）定价与周期
#
# 价格全部可通过 .env 覆盖，方便调价不改代码。
# 默认值是占位价，正式定价请在 .env 里设置。
# ============================================================

import os
from dataclasses import dataclass
from typing import Dict, List, Optional


def _cents(env_name: str, default: int) -> int:
    """从环境变量读价格（单位：分），非法值回落到默认值。"""
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


@dataclass(frozen=True)
class MembershipPlan:
    code: str            # 商品编码，写入订单 product_code
    level: str           # "vip_daily" | "vip" | "svip"
    period: str          # "monthly" | "yearly"
    days: int            # 有效期天数
    amount_cents: int
    label: str


# 会员等级顺序，用于比较升降级
LEVEL_ORDER = {"normal": 0, "vip_daily": 1, "vip": 2, "svip": 3}

MEMBERSHIP_PLANS: Dict[str, MembershipPlan] = {
    "vip_daily": MembershipPlan(
        code="vip_daily", level="vip_daily", period="daily", days=1,
        amount_cents=600, label="一日会员",
    ),
    "vip_monthly": MembershipPlan(
        code="vip_monthly", level="vip", period="monthly", days=31,
        amount_cents=_cents("PRICE_VIP_MONTHLY_CENTS", 6990), label="VIP 包月",
    ),
    "vip_yearly": MembershipPlan(
        code="vip_yearly", level="vip", period="yearly", days=366,
        amount_cents=_cents("PRICE_VIP_YEARLY_CENTS", 69990), label="VIP 包年",
    ),
    "svip_monthly": MembershipPlan(
        code="svip_monthly", level="svip", period="monthly", days=31,
        amount_cents=_cents("PRICE_SVIP_MONTHLY_CENTS", 12990), label="SVIP 包月",
    ),
    "svip_yearly": MembershipPlan(
        code="svip_yearly", level="svip", period="yearly", days=366,
        amount_cents=_cents("PRICE_SVIP_YEARLY_CENTS", 129990), label="SVIP 包年",
    ),
}

# 海外网页使用独立的美元定价；人民币渠道继续读取 MembershipPlan.amount_cents。
USD_MEMBERSHIP_PRICE_CENTS = {
    "vip_daily": _cents("PRICE_USD_VIP_DAILY_CENTS", 10),
    "vip_monthly": _cents("PRICE_USD_VIP_MONTHLY_CENTS", 10),
    "vip_yearly": _cents("PRICE_USD_VIP_YEARLY_CENTS", 10),
    "svip_monthly": _cents("PRICE_USD_SVIP_MONTHLY_CENTS", 10),
    "svip_yearly": _cents("PRICE_USD_SVIP_YEARLY_CENTS", 10),
}

# SVIP 需要声音复刻能力，复刻注册接口对接完成前不对外售卖
SVIP_SALES_ENABLED = os.environ.get("SVIP_SALES_ENABLED", "true").lower() in {
    "1", "true", "yes", "on"
}


def get_membership_plan(code: str, allow_unavailable_svip: bool = False) -> MembershipPlan:
    plan = MEMBERSHIP_PLANS.get(str(code or "").strip())
    if not plan:
        raise ValueError("会员套餐不存在")
    if plan.level == "svip" and not SVIP_SALES_ENABLED and not allow_unavailable_svip:
        raise ValueError("SVIP 暂未开放购买")
    return plan


def membership_price_for_user(
    plan: MembershipPlan, current_level: str = "normal", currency: str = "CNY"
) -> int:
    """按币种返回会员价格；VIP 升级 SVIP 月卡时首月只收差价。"""
    currency = str(currency or "CNY").upper()
    amount_cents = USD_MEMBERSHIP_PRICE_CENTS[plan.code] if currency == "USD" else plan.amount_cents
    if str(current_level or "normal") == "vip" and plan.code == "svip_monthly":
        vip_monthly = MEMBERSHIP_PLANS["vip_monthly"]
        vip_amount_cents = (
            USD_MEMBERSHIP_PRICE_CENTS[vip_monthly.code]
            if currency == "USD"
            else vip_monthly.amount_cents
        )
        # USD 测试价下所有套餐统一收费，升级差价不能降为 0。
        if currency == "USD" and amount_cents == vip_amount_cents == 10:
            return 10
        return max(0, amount_cents - vip_amount_cents)
    return amount_cents


def list_membership_plans(currency: str = "CNY") -> List[dict]:
    """列出指定币种的可售会员套餐，供前端渲染。"""
    currency = str(currency or "CNY").upper()
    plans = []
    for plan in MEMBERSHIP_PLANS.values():
        if plan.level == "svip" and not SVIP_SALES_ENABLED:
            continue
        plans.append({
            "code": plan.code,
            "level": plan.level,
            "period": plan.period,
            "period_label": {"daily": "24 小时", "monthly": "按自然月", "yearly": "按自然年"}.get(plan.period, ""),
            "days": plan.days,
            "amount_cents": membership_price_for_user(plan, currency=currency),
            "currency": currency,
            "label": plan.label,
        })
    return plans


def is_membership_product(product_code: str) -> bool:
    return str(product_code or "") in MEMBERSHIP_PLANS


def level_rank(level: str) -> int:
    return LEVEL_ORDER.get(str(level or "normal"), 0)
