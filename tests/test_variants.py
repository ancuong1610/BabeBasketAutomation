"""Owner 2026-12-09: one post per line with up to 4 versions (scents, hair types), one image each;
products the owner cannot buy in her Wiesbaden dm stores are never posted."""

import json
import unittest
from pathlib import Path
from unittest import mock

from babebasket import cli, db, discord, llm, shortlist
from babebasket.stores import dm
from tests.test_pipeline import CFG, GOOD_DRAFT, item, safe

BODY = "Duschgel"
VARIANT_CFG = {**CFG, "groups": {"body": {"per_day": 3}},
               "shortlist": {**CFG["shortlist"], "per_day": 3, "variants_max": 4, "line_repeat_days": 30}}


def gel(pid, name, price=0.55, reviews=900, brand="Balea"):
    return item(pid, brand, name, BODY, 4.7, reviews, price)


class VariantPickTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")

    def pick(self, cfg=VARIANT_CFG, check=safe):
        return shortlist.pick(self.conn, cfg, check=check)

    def test_versions_of_one_line_go_in_one_post(self):
        db.upsert_products(self.conn, [
            gel("1", "Cremedusche Buttermilk & Lemon, 300 ml", reviews=2000),
            gel("2", "Cremedusche Milch & Honig, 300 ml", reviews=1500),
            gel("3", "Cremedusche Vanille & Kokos, 300 ml", reviews=1200),
            gel("4", "Cremedusche pure softness, 300 ml", reviews=1100),
            gel("5", "Cremedusche Mango, 300 ml", reviews=1000),          # a fifth version: over the limit
            gel("6", "Duschgel Men, 500 ml", reviews=1000),              # another size: not a version
            gel("7", "Cremedusche Luxus, 300 ml", price=2.95, reviews=1000),  # other price: not a version
        ])
        picks = self.pick()
        self.assertEqual(picks[0]["product_id"], "1")
        self.assertEqual([v["product_id"] for v in picks[0]["variants"]], ["2", "3", "4"])
        ids = [p["product_id"] for p in picks]
        self.assertNotIn("2", ids)
        self.assertNotIn("6", ids)   # same line (brand + shower): waits, even at another size

    def test_without_variants_max_a_post_stays_single(self):
        db.upsert_products(self.conn, [gel("1", "Cremedusche A, 300 ml"), gel("2", "Cremedusche B, 300 ml")])
        cfg = {**VARIANT_CFG, "shortlist": {**VARIANT_CFG["shortlist"], "variants_max": 1}}
        self.assertNotIn("variants", self.pick(cfg)[0])

    def test_a_version_that_fails_the_check_is_left_out(self):
        db.upsert_products(self.conn, [gel("1", "Cremedusche A, 300 ml", reviews=2000),
                                       gel("2", "Cremedusche B, 300 ml")])
        picks = self.pick(check=lambda p: (p["product_id"] != "2", "online only"))
        self.assertNotIn("variants", picks[0])

    def test_a_dropped_draft_leaves_its_line_free_today(self):
        db.upsert_products(self.conn, [gel("1", "Cremedusche A, 300 ml"), gel("9", "Handcreme Olive, 100 ml")])
        rejected = {"store": "dm", "product_id": "5", "brand": "Balea", "name": "Cremedusche Z, 300 ml",
                    "_rejected": True, "variants": [{"store": "dm", "product_id": "1"}]}
        ids = [p["product_id"] for p in shortlist.pick(self.conn, VARIANT_CFG, check=safe, today=[rejected])]
        self.assertEqual(ids, ["9"])   # 1 was a version of the dropped post: not offered again today
        rejected.pop("variants")
        ids = [p["product_id"] for p in shortlist.pick(self.conn, VARIANT_CFG, check=safe, today=[rejected])]
        self.assertIn("1", ids)        # the dropped post's line and type do not block a replacement

    def test_versions_count_as_drafted(self):
        db.add_draft(self.conn, "dm", "1", {"product": {"store": "dm", "product_id": "1",
                                                        "variants": [{"store": "dm", "product_id": "2"}]}})
        self.assertIn(("dm", "2"), db.recently_drafted(self.conn, 45))


class StoreStockTest(unittest.TestCase):
    STORES = ["D13J", "D43A"]

    def stock(self, reply):
        return dm.in_store("1", self.STORES, fetch=lambda url: reply)

    def test_states(self):
        green = {"icon": "GREEN", "text": "Momentan verfügbar (3 Stück)"}
        red = {"icon": "RED", "text": "Momentan nicht verfügbar"}
        online = {"icon": "RED", "text": "Nicht verfügbar in dm-Märkten"}
        self.assertEqual(self.stock({"D13J": red, "D43A": green}), (True, ""))
        self.assertEqual(self.stock({"D13J": online, "D43A": online})[1], "only sold online (not in dm stores)")
        self.assertIn("out of stock", self.stock({"D13J": red, "D43A": red})[1])
        self.assertFalse(self.stock({"D13J": {"icon": "RED", "text": "Keine Information"}})[0])

    def test_unknown_stock_keeps_the_product(self):
        cfg = {"dm": {"stores": self.STORES}}
        with mock.patch.object(dm, "in_store", return_value=(None, "timeout")):
            self.assertEqual(shortlist.with_store_stock(safe, cfg)({"store": "dm", "product_id": "1"}), (True, ""))
        with mock.patch.object(dm, "in_store", return_value=(False, "only sold online")) as ask:
            check = shortlist.with_store_stock(safe, cfg)
            self.assertEqual(check({"store": "dm", "product_id": "1"}), (False, "only sold online"))
            self.assertEqual(check({"store": "rossmann", "product_id": "9"}), (True, ""))
        ask.assert_called_once()   # Rossmann is not asked

    def test_odd_reply_counts_as_unknown(self):
        self.assertIsNone(self.stock(["not", "a", "dict"])[0])

    def test_no_stores_means_no_check(self):
        self.assertIs(shortlist.with_store_stock(safe, {}), safe)


VARIANT_PRODUCT = {"store": "dm", "product_id": "1", "brand": "Balea", "name": "Cremedusche Lemon, 300 ml",
                   "price_eur": 0.55, "image_url": "https://img/1",
                   "variants": [{"store": "dm", "product_id": "2", "brand": "Balea", "name": "Cremedusche Honig, 300 ml",
                                 "price_eur": 0.55, "rating": 4.7, "review_count": 90, "image_url": "https://img/2",
                                 "product_url": "https://www.dm.de/p/d/2/"}]}


class VariantPostTest(unittest.TestCase):
    def test_caption_prompt_names_every_version(self):
        messages = llm.build_messages(VARIANT_PRODUCT, {}, [], variants=[(VARIANT_PRODUCT["variants"][0], {})])
        text = messages[1]["content"]
        self.assertIn("MỘT DÒNG", text)
        self.assertIn("2 phiên bản", text)
        self.assertIn("Cremedusche Honig", text)

    def test_comment_and_card_list_the_versions(self):
        info = llm.product_info(GOOD_DRAFT, VARIANT_PRODUCT)
        self.assertIn("Các phiên bản:\n• Cremedusche Lemon, 300 ml\n• Cremedusche Honig, 300 ml", info)
        card = discord.build_card(1, VARIANT_PRODUCT, {"shelf_eur": 0.55, "coupon_pct": 0, "cost_eur": 0.55}, GOOD_DRAFT, [])
        fields = {f["name"]: f["value"] for f in card["embeds"][0]["fields"]}
        name = next(n for n in fields if n.startswith("🎨 Cùng dòng"))
        self.assertIn("2 phiên bản", name)
        self.assertIn("Cremedusche Honig", fields[name])

    def test_one_flat_lay_page_per_version(self):
        made = []

        def build(page, out, cfg, ai=True, **kw):
            made.append((page["product"]["product_id"], page["style"], page["detail"]))
            return str(out)
        payload = {"product": VARIANT_PRODUCT, "variant_details": [{"description": "Honigduft"}]}
        with mock.patch.object(cli, "build_image", side_effect=build):
            pages = cli.make_variant_pages({}, payload, 7, ai=True)
        self.assertEqual(made, [("2", "k1", {"description": "Honigduft"})])
        self.assertEqual(len(pages), 1)
        self.assertTrue(pages[0].startswith("file://") and pages[0].endswith("draft-7-variant1.jpg"))
        self.assertEqual(cli.photo_plan({"product": VARIANT_PRODUCT}, {})["rule"], "variants")


class ScentFalsePositiveTest(unittest.TestCase):
    def test_ingredient_words_are_not_scents(self):
        from babebasket.scene import scent_props

        self.assertEqual(scent_props({"name": "Bodylotion"}, {"description": "gegen Orangenhaut, mit Zitronensäure"}), [])
        self.assertEqual(scent_props({"name": "Duschgel Strawberry"}), ["fresh strawberries"])
        self.assertEqual(scent_props({"name": "Handcreme Cherry Blossom"}), ["cherry blossom branches"])


if __name__ == "__main__":
    unittest.main()
