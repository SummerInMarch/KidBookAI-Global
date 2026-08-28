import math
import os
import uuid
from datetime import timedelta
from typing import Any, Dict, Optional, Tuple

from .time_utils import utc_now


SHIPPING_DISCOUNT_BPS = {
    "normal": 10000,
    "vip_daily": 7700,
    "vip": 7700,
    "svip": 10000,
}
FIXED_SHIPPING_CENTS = 1500
PRINT_SHOP_BY_BINDING = {
    # 普通胶装（无线胶装）由 2 号店承接，蝴蝶精装（蝴蝶对裱）由 1 号店承接。
    "wireless": 2,
    "butterfly": 1,
}
SHIPPING_DRAW_OPTIONS = {
    "vip_daily": ((5000, "5折"), (6000, "6折"), (7000, "7折")),
    "normal": ((10000, "\u0031\u0030\u6298"), (9000, "\u0039\u6298"), (8000, "\u0038\u6298"), (0, "\u514d\u8fd0\u8d39")),
    "vip": ((7700, "77折"), (8800, "88折"), (6600, "66折"), (9000, "9折")),
    "svip": ((1000, "1折"), (2000, "2折"), (3000, "3折")),
}

# 静态省级中心点：只用于估算打印店与收货省份之间的距离，
# 不调用第三方地图服务，也不用于精确导航。
PROVINCE_CENTERS = {
    "北京": (39.9042, 116.4074), "天津": (39.0842, 117.2009),
    "河北": (38.0428, 114.5149), "山西": (37.8735, 112.5627),
    "内蒙古": (40.8174, 111.7662), "辽宁": (41.8057, 123.4315),
    "吉林": (43.8171, 125.3235), "黑龙江": (45.8038, 126.5349),
    "上海": (31.2304, 121.4737), "江苏": (32.0603, 118.7969),
    "浙江": (30.2741, 120.1551), "安徽": (31.8612, 117.2859),
    "福建": (26.0745, 119.2965), "江西": (28.6829, 115.8582),
    "山东": (36.6512, 117.1201), "河南": (34.7466, 113.6254),
    "湖北": (30.5928, 114.3055), "湖南": (28.2282, 112.9388),
    "广东": (23.1291, 113.2644), "广西": (22.8155, 108.3275),
    "海南": (20.0442, 110.1999), "重庆": (29.5630, 106.5516),
    "四川": (30.5728, 104.0668), "贵州": (26.6470, 106.6302),
    "云南": (25.0453, 102.7097), "西藏": (29.6525, 91.1721),
    "陕西": (34.3416, 108.9398), "甘肃": (36.0611, 103.8343),
    "青海": (36.6171, 101.7782), "宁夏": (38.4675, 106.2732),
    "新疆": (43.7930, 87.6271), "台湾": (25.0330, 121.5654),
    "香港": (22.3193, 114.1694), "澳门": (22.1987, 113.5439),
}




class ShippingQuoteError(ValueError):
    pass


def customer_shipping_quote(quote: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return a customer-safe bill without exposing the assigned print shop."""
    if quote is None:
        return None
    result = dict(quote)
    result.pop("print_shop", None)
    result["fulfillment_assignment"] = "automatic"
    return result


class ShippingService:
    """Assign a print shop by binding type and produce a shipping bill."""

    pricing_version = "binding-shop-v1"

    def __init__(self, db, geocoder: Optional[Any] = None):
        self.db = db
        # 保留可注入对象仅用于兼容旧调用方；正式报价不再调用地图服务。
        self.geocoder = geocoder
        self.quote_ttl_seconds = max(
            60,
            int(os.environ.get("SHIPPING_QUOTE_TTL_SECONDS", "1800")),
        )

    def quote(
        self,
        *,
        user_id: int,
        address: Dict[str, Any],
        page_count: int,
        product_amount_cents: int,
        binding_type: str,
        draw_discount_bps: Optional[int] = None,
        draw_label: str = "",
    ) -> Dict[str, Any]:
        shops = self.db.list_print_shops(active_only=True)
        if not shops:
            raise ShippingQuoteError("当前没有可接单的合作打印店，请稍后再试")

        normalized_binding = str(binding_type or "").strip().lower()
        shop_id = PRINT_SHOP_BY_BINDING.get(normalized_binding)
        if shop_id is None:
            raise ShippingQuoteError("请选择有效的装订方式：普通胶装或蝴蝶精装")

        destination_province = _normalize_province(address.get("province"))
        if not destination_province:
            raise ShippingQuoteError("收货地址不完整，无法计算运费")
        shop = next((item for item in shops if int(item.get("id")) == shop_id), None)
        if not shop:
            raise ShippingQuoteError(f"{normalized_binding}对应的合作打印店暂不可接单")
        distance_km = _province_distance_km(
            destination_province,
            _normalize_province(shop.get("province")),
        )
        membership = self.db.get_membership(int(user_id))
        membership_level = str(membership.get("level", "normal"))
        if draw_discount_bps is not None:
            allowed_draws = {bps for bps, _label in SHIPPING_DRAW_OPTIONS.get(membership_level, ())}
            if int(draw_discount_bps) not in allowed_draws:
                raise ShippingQuoteError("抽签结果与当前会员等级不匹配")
            discount_bps = int(draw_discount_bps)
        else:
            discount_bps = SHIPPING_DISCOUNT_BPS.get(membership_level, 10000)
        # 保留省份估算距离供订单快照展示；原始运费统一为15元，会员折扣/抽签再在此基础上计算。
        original_shipping_cents = FIXED_SHIPPING_CENTS
        shipping_rule = "固定运费15元"
        shipping_amount_cents = (
            original_shipping_cents * discount_bps + 5000
        ) // 10000
        shipping_discount_cents = original_shipping_cents - shipping_amount_cents
        created_at = utc_now()

        return {
            "quote_id": uuid.uuid4().hex,
            "pricing_version": self.pricing_version,
            "created_at": created_at.isoformat(),
            "expires_at": (
                created_at + timedelta(seconds=self.quote_ttl_seconds)
            ).isoformat(),
            "page_count": int(page_count),
            "product_amount_cents": int(product_amount_cents),
            "original_shipping_cents": original_shipping_cents,
            "shipping_discount_cents": shipping_discount_cents,
            "shipping_amount_cents": shipping_amount_cents,
            "total_amount_cents": int(product_amount_cents) + shipping_amount_cents,
            "membership_level": membership_level,
            "shipping_discount_bps": discount_bps,
            "shipping_draw_label": str(draw_label or ""),
            "distance_km": round(distance_km, 1),
            "shipping_rule": shipping_rule,
            "print_shop": {
                "id": int(shop["id"]),
                "name": str(shop.get("name", "")),
                "province": str(shop.get("province", "")),
                "city": str(shop.get("city", "")),
                "district": str(shop.get("district", "")),
                "address": str(shop.get("address", "")),
            },
        }

    @staticmethod
    def _calculate_shipping(shop: Dict[str, Any], address: Dict[str, Any]) -> Tuple[int, str]:
        if _same_region(shop.get("city"), address.get("city")):
            amount, rule = shop.get("same_city_shipping_cents", 1200), "同城运费"
        elif _same_region(shop.get("province"), address.get("province")):
            amount, rule = shop.get("same_province_shipping_cents", 1500), "省内运费"
        else:
            amount, rule = shop.get("cross_province_shipping_cents", 2000), "跨省运费"
        if _is_remote_region(address):
            amount = int(amount or 0) + max(0, int(shop.get("remote_surcharge_cents") or 0))
            rule += "（偏远地区）"
        return max(0, int(amount or 0)), rule

    def geocode_print_shop(self, shop: Dict[str, Any]) -> Dict[str, Any]:
        if self.geocoder is not None and hasattr(self.geocoder, "geocode"):
            latitude, longitude = self.geocoder.geocode({**shop, "detail": shop.get("address", "")})
            return {**shop, "latitude": latitude, "longitude": longitude}
        latitude, longitude = _province_center(shop.get("province"))
        return {**shop, "latitude": latitude, "longitude": longitude}


def validate_print_shop(data: Dict[str, Any]) -> Dict[str, Any]:
    name = str(data.get("name", "") or "").strip()
    address = str(data.get("address", "") or "").strip()
    if not name:
        raise ValueError("请填写打印店名称")
    if not address:
        raise ValueError("请填写打印店详细地址")

    def non_negative_int(key: str, default: int) -> int:
        try:
            value = int(data.get(key, default))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} 必须是整数") from exc
        if value < 0:
            raise ValueError(f"{key} 不能小于0")
        return value

    status = str(data.get("status", "active") or "active").strip()
    if status not in {"active", "inactive"}:
        raise ValueError("打印店状态无效")
    return {
        "name": name[:120],
        "province": str(data.get("province", "") or "").strip()[:40],
        "city": str(data.get("city", "") or "").strip()[:40],
        "district": str(data.get("district", "") or "").strip()[:40],
        "address": address[:240],
        "same_city_shipping_cents": non_negative_int("same_city_shipping_cents", 1200),
        "same_province_shipping_cents": non_negative_int("same_province_shipping_cents", 1500),
        "cross_province_shipping_cents": non_negative_int("cross_province_shipping_cents", 2000),
        "remote_surcharge_cents": non_negative_int("remote_surcharge_cents", 0),
        "max_distance_km": non_negative_int("max_distance_km", 0),
        "status": status,
    }


def _haversine_km(
    latitude_a: float,
    longitude_a: float,
    latitude_b: float,
    longitude_b: float,
) -> float:
    radius_km = 6371.0088
    lat_a, lat_b = math.radians(latitude_a), math.radians(latitude_b)
    delta_lat = math.radians(latitude_b - latitude_a)
    delta_lon = math.radians(longitude_b - longitude_a)
    value = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat_a) * math.cos(lat_b) * math.sin(delta_lon / 2) ** 2
    )
    return radius_km * 2 * math.atan2(math.sqrt(value), math.sqrt(1 - value))


def _normalize_province(value: Any) -> str:
    text = str(value or "").strip()
    aliases = {
        "广西壮族自治区": "广西",
        "宁夏回族自治区": "宁夏",
        "新疆维吾尔自治区": "新疆",
        "内蒙古自治区": "内蒙古",
        "西藏自治区": "西藏",
        "香港特别行政区": "香港",
        "澳门特别行政区": "澳门",
    }
    if text in aliases:
        return aliases[text]
    for suffix in ("省", "市", "自治区", "特别行政区"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
    return {"内蒙": "内蒙古"}.get(text, text)


def _province_center(province: Any) -> Tuple[float, float]:
    center = PROVINCE_CENTERS.get(_normalize_province(province))
    return center if center else (0.0, 0.0)


def _province_distance_km(left: Any, right: Any) -> float:
    left_center = PROVINCE_CENTERS.get(_normalize_province(left))
    right_center = PROVINCE_CENTERS.get(_normalize_province(right))
    if not left_center or not right_center:
        # 未收录的省级名称仍允许报价，按跨省保守估算处理。
        return 1000.0
    if _normalize_province(left) == _normalize_province(right):
        return 0.0
    return _haversine_km(*left_center, *right_center)


def _optional_coordinate(value: Any, minimum: float, maximum: float) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        coordinate = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(coordinate) or coordinate < minimum or coordinate > maximum:
        return None
    return coordinate


def _same_region(left: Any, right: Any) -> bool:
    return str(left or "").replace("省", "").replace("市", "").strip() == str(right or "").replace("省", "").replace("市", "").strip()


def _is_remote_region(address: Dict[str, Any]) -> bool:
    text = "".join(str(address.get(key, "") or "") for key in ("province", "city", "district"))
    return any(name in text for name in ("新疆", "西藏", "内蒙古", "青海", "宁夏", "海南"))
