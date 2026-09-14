from dataclasses import dataclass
from typing import List


@dataclass(frozen=True)
class BookPrice:
    page_count: int
    amount_cents: int
    label: str
    edition: str = "electronic"  # "electronic" | "physical"
    binding_type: str = ""  # "wireless" | "butterfly"


# 临时 USD 测试价：所有海外商品统一为 $0.10；纸质书运费仍由顺丰到付。
USD_TEST_PRODUCT_CENTS = 10
ELECTRONIC_FIXED_PRICES = {12: USD_TEST_PRODUCT_CENTS, 20: USD_TEST_PRODUCT_CENTS, 32: USD_TEST_PRODUCT_CENTS}
ELECTRONIC_CUSTOM_BASE_CENTS = USD_TEST_PRODUCT_CENTS
ELECTRONIC_CUSTOM_EXTRA_PER_PAGE_CENTS = 0

NEW_PHYSICAL_BINDING_PRICES = {
    "wireless": {"base_20": USD_TEST_PRODUCT_CENTS, "base_32": USD_TEST_PRODUCT_CENTS, "extra": 0, "label": "Perfect-bound hardcover"},
    "butterfly": {"base_20": USD_TEST_PRODUCT_CENTS, "base_32": USD_TEST_PRODUCT_CENTS, "extra": 0, "label": "Butterfly lay-flat hardcover"},
}
# 兼容未提供装订方式的历史内部调用；海外网页会始终提供 binding_type。
FIXED_PRICES = {
    20: BookPrice(20, 1049, "20-page perfect-bound hardcover", edition="physical", binding_type="wireless"),
    32: BookPrice(32, 1349, "32-page perfect-bound hardcover", edition="physical", binding_type="wireless"),
}
CUSTOM_EXTRA_PER_PAGE_CENTS = 30


def get_physical_price(page_count: int, binding_type: str = "") -> BookPrice:
    """Return the locked USD product price for a physical edition."""
    try:
        pages = int(page_count)
    except (TypeError, ValueError) as exc:
        raise ValueError("页数必须是整数") from exc

    binding_key = binding_type or "wireless"
    binding = NEW_PHYSICAL_BINDING_PRICES.get(binding_key)
    if not binding:
        raise ValueError("请选择有效的装订方式：无线精装或蝴蝶对裱")
    if pages == 20:
        amount = binding["base_20"]
    elif pages == 32:
        amount = binding["base_32"]
    elif 33 <= pages <= 50:
        amount = binding["base_32"] + (pages - 32) * binding["extra"]
    else:
        raise ValueError("纸质版页数只能选择20、32，或33至50页")
    return BookPrice(
        pages,
        amount,
        f"{pages}-page {binding['label']}",
        edition="physical",
        binding_type=binding_key,
    )


def get_electronic_price(page_count: int) -> BookPrice:
    """Return the locked USD price for an electronic edition."""
    try:
        pages = int(page_count)
    except (TypeError, ValueError) as exc:
        raise ValueError("页数必须是整数") from exc

    if pages in ELECTRONIC_FIXED_PRICES:
        return BookPrice(pages, ELECTRONIC_FIXED_PRICES[pages], f"{pages}-page digital storybook")
    if 33 <= pages <= 50:
        amount = ELECTRONIC_CUSTOM_BASE_CENTS + (pages - 32) * ELECTRONIC_CUSTOM_EXTRA_PER_PAGE_CENTS
        return BookPrice(pages, amount, f"{pages}-page digital storybook")
    raise ValueError("页数只能选择12、20、32，或33至50页")


def get_book_price(page_count: int, edition: str = "electronic", binding_type: str = "") -> BookPrice:
    """Return an authoritative USD price; client-side amounts are never trusted."""
    if edition == "physical":
        return get_physical_price(page_count, binding_type=binding_type)
    return get_electronic_price(page_count)


def list_book_prices() -> List[dict]:
    """List public USD prices for the web checkout."""
    result = []
    for pages in [12, 20, 32]:
        electronic = get_electronic_price(pages)
        item = {
            "page_count": pages,
            "electronic_amount_cents": electronic.amount_cents,
            "electronic_label": electronic.label,
            "label": f"{pages} pages",
            "currency": "USD",
        }
        if pages >= 20:
            item["binding_prices"] = {
                key: get_physical_price(pages, binding_type=key).amount_cents
                for key in NEW_PHYSICAL_BINDING_PRICES
            }
            item["physical_shipping_collect"] = True
        result.append(item)
    result.append({
        "page_count_min": 33,
        "page_count_max": 50,
        "electronic_base_amount_cents": ELECTRONIC_CUSTOM_BASE_CENTS,
        "electronic_extra_per_page_cents": ELECTRONIC_CUSTOM_EXTRA_PER_PAGE_CENTS,
        "binding_prices": {
            key: {"base_amount_cents": value["base_32"], "extra_per_page_cents": value["extra"]}
            for key, value in NEW_PHYSICAL_BINDING_PRICES.items()
        },
        "label": "33-50 pages",
        "currency": "USD",
        "physical_shipping_collect": True,
    })
    return result