import unittest

from backend.core.shipping import (
    ShippingQuoteError,
    ShippingService,
    customer_shipping_quote,
    validate_print_shop,
)


class FakeDatabase:
    def __init__(self, shops, level="normal"):
        self.shops = shops
        self.level = level

    def list_print_shops(self, active_only=False):
        if active_only:
            return [shop for shop in self.shops if shop.get("status") == "active"]
        return list(self.shops)

    def get_membership(self, _user_id):
        return {"level": self.level, "status": "active"}


class FakeGeocoder:
    def __init__(self, latitude=30.0, longitude=120.0):
        self.latitude = latitude
        self.longitude = longitude

    def geocode(self, _address):
        return self.latitude, self.longitude


def shop(shop_id, latitude, longitude, **overrides):
    result = {
        "id": shop_id,
        "name": f"shop-{shop_id}",
        "province": "浙江省",
        "city": "杭州市",
        "district": "西湖区",
        "address": "测试路1号",
        "latitude": latitude,
        "longitude": longitude,
        "base_shipping_cents": 1200,
        "included_distance_km": 50,
        "distance_step_km": 500,
        "extra_per_step_cents": 300,
        "max_distance_km": 0,
        "status": "active",
    }
    result.update(overrides)
    return result


class ShippingServiceTest(unittest.TestCase):
    def test_assigns_shop_by_binding_type_and_snapshots_total(self):
        db = FakeDatabase([
            shop(1, 31.0, 121.0),
            shop(2, 30.01, 120.01),
        ])
        quote = ShippingService(db, FakeGeocoder()).quote(
            user_id=7,
            address={"province": "浙江省", "city": "杭州市", "detail": "客户地址"},
            page_count=12,
            product_amount_cents=9990,
            binding_type="wireless",
        )
        self.assertEqual(quote["print_shop"]["id"], 2)
        butterfly_quote = ShippingService(db, FakeGeocoder()).quote(
            user_id=7,
            address={"province": "浙江省", "city": "杭州市", "detail": "客户地址"},
            page_count=12,
            product_amount_cents=9990,
            binding_type="butterfly",
        )
        self.assertEqual(butterfly_quote["print_shop"]["id"], 1)
        self.assertEqual(quote["shipping_amount_cents"], 1500)
        self.assertEqual(quote["total_amount_cents"], 11490)
        self.assertEqual(quote["shipping_discount_bps"], 10000)

    def test_applies_vip_and_svip_discount_only_to_shipping(self):
        for level, bps, shipping_cents in (
            ("vip", 7700, 1155),
            ("svip", 10000, 1500),
        ):
            with self.subTest(level=level):
                quote = ShippingService(
                    FakeDatabase([shop(2, 30.01, 120.01)], level=level),
                    FakeGeocoder(),
                ).quote(
                    user_id=8,
                    address={"province": "浙江省", "city": "杭州市", "detail": "客户地址"},
                    page_count=12,
                    product_amount_cents=9990,
                    binding_type="wireless",
                )
                self.assertEqual(quote["shipping_discount_bps"], bps)
                self.assertEqual(quote["shipping_amount_cents"], shipping_cents)
                self.assertEqual(quote["total_amount_cents"], 9990 + shipping_cents)

    def test_binding_assignment_ignores_distance_and_uses_fixed_shipping(self):
        quote = ShippingService(
            FakeDatabase([
                shop(1, 30.001, 120.001, same_city_shipping_cents=1500),
                shop(2, 31.0, 121.0, same_city_shipping_cents=1200),
            ]),
            FakeGeocoder(),
        ).quote(
            user_id=8,
            address={"province": "浙江省", "city": "杭州市", "detail": "客户地址"},
            page_count=12,
            product_amount_cents=9990,
            binding_type="wireless",
        )
        self.assertEqual(quote["print_shop"]["id"], 2)
        self.assertEqual(quote["shipping_rule"], "固定运费15元")

    def test_binding_assignment_does_not_fallback_when_target_shop_is_unavailable(self):
        shops = [
            shop(1, 35.0, 120.0, cross_province_shipping_cents=2200),
            shop(2, 35.0, 120.0),
        ]
        quote = ShippingService(
            FakeDatabase(shops),
            FakeGeocoder(),
        ).quote(
            user_id=9,
            address={"province": "江苏省", "city": "南京市", "detail": "客户地址"},
            page_count=20,
            product_amount_cents=15990,
            binding_type="wireless",
        )
        self.assertEqual(quote["print_shop"]["id"], 2)

        shops[1]["status"] = "inactive"
        with self.assertRaisesRegex(ShippingQuoteError, "暂不可接单"):
            ShippingService(FakeDatabase(shops), FakeGeocoder()).quote(
                user_id=9,
                address={"province": "江苏省", "city": "南京市", "detail": "客户地址"},
                page_count=20,
                product_amount_cents=15990,
                binding_type="wireless",
            )

    def test_requires_active_shop(self):
        with self.assertRaisesRegex(ShippingQuoteError, "合作打印店"):
            ShippingService(
                FakeDatabase([shop(2, 30.0, 120.0, status="inactive")]),
                FakeGeocoder(),
            ).quote(
                user_id=1,
                address={"detail": "客户地址"},
                page_count=12,
                product_amount_cents=9990,
                binding_type="wireless",
            )

    def test_customer_bill_hides_automatically_assigned_shop(self):
        quote = {
            "total_amount_cents": 11490,
            "print_shop": {"id": 1, "name": "内部打印店"},
        }

        customer_quote = customer_shipping_quote(quote)

        self.assertNotIn("print_shop", customer_quote)
        self.assertEqual(customer_quote["fulfillment_assignment"], "automatic")
        self.assertIn("print_shop", quote)

    def test_print_shop_validation_requires_address_not_coordinates(self):
        with self.assertRaisesRegex(ValueError, "详细地址"):
            validate_print_shop({
                "name": "测试店",
            })

    def test_print_shop_address_is_geocoded_by_system(self):
        fields = validate_print_shop({"name": "测试店", "address": "测试路1号"})
        result = ShippingService(FakeDatabase([]), FakeGeocoder(30.2, 120.1)).geocode_print_shop(fields)
        self.assertEqual(result["latitude"], 30.2)
        self.assertEqual(result["longitude"], 120.1)


if __name__ == "__main__":
    unittest.main()
