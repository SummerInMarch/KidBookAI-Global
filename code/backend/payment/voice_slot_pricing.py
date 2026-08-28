# payment/voice_slot_pricing.py
# ============================================================
# 声音复刻「音色槽位」的阶梯定价与批量采购决策
#
# 槽位是一次性买断：付一次钱永久持有，附赠 15 次训练机会。
# 阶梯按「单次下单数量」计价，所以攒够一批再下单能显著降本。
#
# 关键特性：阶梯边界上「多买反而更便宜」。
#   买 50 个 → 50 × 138 = 6900 元
#   买 51 个 → 51 × 88  = 4488 元（便宜 2412 元，还多 1 个槽）
# 所以决策不是「买正好够的数量」，而是「买总价最低且够用的数量」。
# ============================================================

from dataclasses import dataclass
from typing import List, Optional


@dataclass(frozen=True)
class SlotTier:
    min_qty: int
    max_qty: int
    unit_price_cents: int


# 单价单位：分
SLOT_TIERS: List[SlotTier] = [
    SlotTier(1, 50, 13800),
    SlotTier(51, 100, 8800),
    SlotTier(101, 200, 5800),
    SlotTier(201, 5000, 3800),
    SlotTier(5001, 10000, 2800),
]

MAX_ORDER_QTY = SLOT_TIERS[-1].max_qty


@dataclass(frozen=True)
class PurchasePlan:
    quantity: int            # 建议下单数量
    unit_price_cents: int
    total_cents: int
    covers: int              # 本次需要覆盖的排队人数
    spare: int               # 多买出来的备用槽位
    naive_total_cents: int   # 按「买正好够」计算的花费，用于展示节省额

    @property
    def saving_cents(self) -> int:
        return max(0, self.naive_total_cents - self.total_cents)

    def to_dict(self) -> dict:
        return {
            "quantity": self.quantity,
            "unit_price_cents": self.unit_price_cents,
            "total_cents": self.total_cents,
            "covers": self.covers,
            "spare": self.spare,
            "naive_total_cents": self.naive_total_cents,
            "saving_cents": self.saving_cents,
        }


def unit_price_for(quantity: int) -> int:
    """给定下单数量对应的单价。"""
    if quantity <= 0:
        raise ValueError("下单数量必须为正")
    for tier in SLOT_TIERS:
        if tier.min_qty <= quantity <= tier.max_qty:
            return tier.unit_price_cents
    # 超过最大档按最优惠单价算
    return SLOT_TIERS[-1].unit_price_cents


def plan_purchase(pending_count: int) -> Optional[PurchasePlan]:
    """给出覆盖 pending_count 个排队用户的最省钱下单方案。

    枚举每个阶梯：要么买正好 pending_count 个，要么凑到该阶梯的起订量，
    取总价最低的那个。凑到高一档时多出来的槽位留作库存，下一批直接用。
    """
    if pending_count <= 0:
        return None
    if pending_count > MAX_ORDER_QTY:
        pending_count = MAX_ORDER_QTY

    naive_total = pending_count * unit_price_for(pending_count)

    best: Optional[PurchasePlan] = None
    candidates = {pending_count}
    for tier in SLOT_TIERS:
        # 只考虑「够用」的数量：凑不到 pending_count 的档位不能选
        if tier.max_qty >= pending_count:
            candidates.add(max(pending_count, tier.min_qty))

    for qty in sorted(candidates):
        if qty > MAX_ORDER_QTY:
            continue
        unit = unit_price_for(qty)
        total = qty * unit
        # 同价取数量少的，避免无意义地囤货
        if best is None or total < best.total_cents:
            best = PurchasePlan(
                quantity=qty,
                unit_price_cents=unit,
                total_cents=total,
                covers=pending_count,
                spare=qty - pending_count,
                naive_total_cents=naive_total,
            )
    return best


def next_tier_hint(pending_count: int) -> Optional[dict]:
    """距离下一个更便宜的档位还差几个人。

    用于运营判断「再等等是不是更划算」——但注意等待有 3 天上限，
    不能为了凑单让用户无限期等下去。
    """
    if pending_count <= 0:
        return None
    current_unit = unit_price_for(pending_count)
    for tier in SLOT_TIERS:
        if tier.unit_price_cents < current_unit and tier.min_qty > pending_count:
            return {
                "need_more": tier.min_qty - pending_count,
                "tier_min_qty": tier.min_qty,
                "unit_price_cents": tier.unit_price_cents,
                "current_unit_price_cents": current_unit,
            }
    return None
