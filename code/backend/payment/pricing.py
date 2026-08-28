from dataclasses import dataclass
from typing import List


@dataclass(frozen=True)
class BookPrice:
    page_count: int
    amount_cents: int
    label: str
    edition: str = "electronic"  # "electronic" | "physical"
    binding_type: str = ""  # "wireless" | "butterfly"（实物版新定价）


# --- 实物版商品定价（运费在结算时另行计算） ---
FIXED_PRICES = {
    12: BookPrice(12, 10990, "12页绘本", edition="physical"),
    20: BookPrice(20, 15990, "20页绘本", edition="physical"),
    30: BookPrice(30, 19990, "30页绘本", edition="physical"),
}

# 电子版固定套餐价格；33-50页电子版按每增加1页加1元。
ELECTRONIC_FIXED_PRICES = {
    12: 1990,
    20: 2990,
    32: 3990,  # 保持原30页39.9元价格
}

# 历史实物入口的31-50页定制档每页加4元；新版网页入口使用装订方式价格。
CUSTOM_EXTRA_PER_PAGE_CENTS = 400
ELECTRONIC_CUSTOM_BASE_CENTS = 3990  # 32页电子版39.9元
ELECTRONIC_CUSTOM_EXTRA_PER_PAGE_CENTS = 100  # 32页以上电子版每页加1元

NEW_PHYSICAL_BINDING_PRICES = {
    "wireless": {"base_20": 6990, "base_32": 8990, "extra": 200, "label": "无线精装"},
    "butterfly": {"base_20": 9990, "base_32": 12990, "extra": 300, "label": "蝴蝶对裱"},
}


def get_physical_price(page_count: int, binding_type: str = "") -> BookPrice:
    """获取实物版商品价格；传入装订方式时使用新版20/32页阶梯。"""
    try:
        pages = int(page_count)
    except (TypeError, ValueError) as exc:
        raise ValueError("页数必须是整数") from exc

    if binding_type:
        binding = NEW_PHYSICAL_BINDING_PRICES.get(binding_type)
        if not binding:
            raise ValueError("请选择有效的装订方式：无线精装或蝴蝶对裱")
        if pages == 20:
            amount = binding["base_20"]
        elif pages == 32:
            amount = binding["base_32"]
        elif 33 <= pages <= 50:
            amount = binding["base_32"] + (pages - 32) * binding["extra"]
        else:
            raise ValueError("实物版+电子版页数只能选择20页、32页，或33至50页")
        return BookPrice(
            pages,
            amount,
            f"{pages}页{binding['label']}",
            edition="physical",
            binding_type=binding_type,
        )

    # 未传装订方式的旧入口继续使用原价，兼容企业微信和历史订单流程。
    if pages in FIXED_PRICES:
        return FIXED_PRICES[pages]
    if 31 <= pages <= 50:
        amount = 19990 + (pages - 30) * CUSTOM_EXTRA_PER_PAGE_CENTS
        return BookPrice(pages, amount, f"{pages}页定制绘本", edition="physical")
    raise ValueError("页数只能选择12、20、30，或31至50页")


def get_electronic_price(page_count: int) -> BookPrice:
    """获取电子版价格：固定档按套餐价，32页以上每页加1元。"""
    try:
        pages = int(page_count)
    except (TypeError, ValueError) as exc:
        raise ValueError("页数必须是整数") from exc

    if pages in ELECTRONIC_FIXED_PRICES:
        return BookPrice(pages, ELECTRONIC_FIXED_PRICES[pages], f"{pages}页电子版", edition="electronic")
    if 33 <= pages <= 50:
        electronic_amount = ELECTRONIC_CUSTOM_BASE_CENTS + (pages - 32) * ELECTRONIC_CUSTOM_EXTRA_PER_PAGE_CENTS
        return BookPrice(pages, electronic_amount, f"{pages}页电子版", edition="electronic")
    raise ValueError("页数只能选择12、20、32，或33至50页")


def get_book_price(page_count: int, edition: str = "electronic", binding_type: str = "") -> BookPrice:
    """获取绘本价格

    Args:
        page_count: 页数
        edition: "electronic" 电子版 | "physical" 实物版

    实物版返回商品价格；运费由 ShippingService 根据打印店和收货地址另算。
    电子版固定档价格为12页19.9元、20页29.9元、32页39.9元；33-50页每页加1元。
    新版网页实物版按装订方式定价；未传装订方式时保留旧入口的兼容价格。
    购买实物版同时获得电子版
    """
    if edition == "physical":
        return get_physical_price(page_count, binding_type=binding_type)
    return get_electronic_price(page_count)


def list_book_prices() -> List[dict]:
    """列出所有套餐价格（含实物版和电子版）"""
    result = []
    for pages in [12, 20, 32]:
        physical = get_physical_price(pages, binding_type="wireless") if pages >= 20 else get_physical_price(pages)
        electronic = get_electronic_price(pages)
        item = {
            "page_count": pages,
            "physical_amount_cents": physical.amount_cents,
            "electronic_amount_cents": electronic.amount_cents,
            "physical_label": physical.label,
            "electronic_label": electronic.label,
            "label": f"{pages}页",
            "physical_shipping_excluded": True,
        }
        if pages >= 20:
            item["binding_prices"] = {
                key: get_physical_price(pages, binding_type=key).amount_cents
                for key in NEW_PHYSICAL_BINDING_PRICES
            }
        result.append(item)
    result.append({
        "page_count_min": 33,
        "page_count_max": 50,
        "binding_prices": {
            key: {
                "base_amount_cents": value["base_32"],
                "extra_per_page_cents": value["extra"],
            }
            for key, value in NEW_PHYSICAL_BINDING_PRICES.items()
        },
        "physical_base_amount_cents": NEW_PHYSICAL_BINDING_PRICES["wireless"]["base_32"],
        "extra_per_page_cents": NEW_PHYSICAL_BINDING_PRICES["wireless"]["extra"],
        "electronic_base_amount_cents": ELECTRONIC_CUSTOM_BASE_CENTS,
        "electronic_extra_per_page_cents": ELECTRONIC_CUSTOM_EXTRA_PER_PAGE_CENTS,
        "label": "33-50页定制",
        "physical_shipping_excluded": True,
    })
    return result
