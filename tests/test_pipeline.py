import json
import unittest
from unittest import mock

from babebasket import db, discord, llm, pricing, shortlist
from babebasket.config import ROOT
from babebasket.stores import rossmann

CFG = {
    "pricing": {"vnd_per_eur": 30000, "shipping_vnd_per_item": 0, "markup": 0.35, "round_to_thousand": 5},
    "coupons": {"dm": 0, "rossmann": 10},
    "shortlist": {"per_day": 3, "min_rating": 4.2, "min_reviews": 30, "repeat_after_days": 45,
                  "preferred_brands": ["Balea"]},
}


def product(pid, brand="Balea", rating=4.6, reviews=500, price=2.95, store="dm"):
    return {"store": store, "product_id": pid, "gtin": "", "brand": brand, "name": f"Produkt {pid}",
            "price_eur": price, "unit_price": "", "rating": rating, "review_count": reviews,
            "categories": "", "image_url": "https://img", "product_url": "https://www.dm.de/p/d/1/"}


GROUPS = {"hair": {"per_day": 3}, "body": {"per_day": 2},
          "extra": {"per_day": 1, "min_rating": 4.5, "min_reviews": 100}}
SHOP = {**CFG, "groups": GROUPS,
        "shortlist": {**CFG["shortlist"], "per_day": 6, "sweet_spot_eur": 10, "max_price_eur": 20,
                      "max_price_gift_set_eur": 40}}


class PricingTest(unittest.TestCase):
    def test_same_numbers_as_the_price_sheet(self):
        # sheet rows SP191 (son bóng, €2.95, 50 g) and SP071 (Shirin scrub, €7.95, 300 g)
        q = pricing.quote(2.95, "dm", {}, weight_g=50)
        self.assertEqual((q["cost_vnd"], q["sale_vnd"]), (111988, 173000))
        q = pricing.quote(7.95, "dm", {}, weight_g=300)
        self.assertEqual((q["cost_vnd"], q["sale_vnd"], q["deposit_vnd"]), (329338, 507000, 254000))
        self.assertEqual(q["cost_eur"], 7.95)

    def test_weight_from_pack_size(self):
        self.assertEqual(pricing.estimate_weight("Spülung Repair, 200 ml"), (260, True))
        self.assertEqual(pricing.estimate_weight("Shampoo, 1.000 ml"), (1180, True))
        self.assertEqual(pricing.estimate_weight("Körperöl Rose, 100 ml"), (200, True))   # glass bottle
        self.assertEqual(pricing.estimate_weight("Lipgloss 005 Petal, 5,4 ml"), (50, True))
        self.assertEqual(pricing.estimate_weight("Duschgel, 2 x 250 ml")[0], 610)
        self.assertEqual(pricing.estimate_weight("Wattepads 80 St"), (300, True))

    def test_card_says_which_discount_is_in_the_price(self):
        base = {"store": "dm", "product_id": "1", "brand": "B", "name": "N, 200 ml"}
        plain = discord.build_card(1, base, pricing.quote(3.0, "dm", {}, name=base["name"]), GOOD_DRAFT, [])
        fields = {f["name"]: f["value"] for f in plain["embeds"][0]["fields"]}
        self.assertIn("giá thường", fields["💰 Giá bán dự tính"])
        self.assertIn("ước lượng", fields["Vốn · CTV · Cọc · Cân"])
        with_coupon = discord.build_card(1, base, pricing.quote(3.0, "dm", {}, 20, name=base["name"]), GOOD_DRAFT, [])
        self.assertIn("đã trừ coupon −20%", {f["name"]: f["value"] for f in with_coupon["embeds"][0]["fields"]}
                      ["💰 Giá bán dự tính"])
        offer = dict(base, store="rossmann", coupon={"percent": 25, "in_price": 1})
        card = discord.build_card(1, offer, pricing.quote(3.0, "rossmann", {}), GOOD_DRAFT, [])
        self.assertIn("đang giảm giá −25%", {f["name"]: f["value"] for f in card["embeds"][0]["fields"]}
                      ["💰 Giá bán dự tính"])

    def test_store_coupon_lowers_cost(self):
        q = pricing.quote(10.0, "rossmann", CFG)
        self.assertEqual(q["cost_eur"], 9.0)
        self.assertEqual(q["coupon_pct"], 10)


def safe(_product):
    return True, ""


def item(pid, brand, name, cats, rating=4.6, reviews=500, price=3.95, store="dm"):
    p = product(pid, brand, rating, reviews, price, store)
    p.update(name=name, categories=cats)
    return p


SHAMPOO = "Shampoo"


class ShortlistTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")

    def pick(self, cfg=CFG, check=safe, **kw):
        return [p["product_id"] for p in shortlist.pick(self.conn, cfg, check=check, **kw)]

    def test_filters_ranks_and_limits_brand_repeats(self):
        cfg = {**CFG, "groups": {"hair": {"per_day": 3}}}
        db.upsert_products(self.conn, [
            item("1", "Balea", "Haarkur A", SHAMPOO, 4.8, 2000),
            item("2", "Balea", "Haaröl B", SHAMPOO, 4.7, 1500),
            item("3", "Balea", "Leave-In C", SHAMPOO, 4.7, 1400),   # third Balea: dropped for variety
            item("4", "Garnier", "Schaumfestiger D", SHAMPOO, 4.5, 800),
            item("5", "Nivea", "Haarkur E", SHAMPOO, 4.9, 10),     # too few reviews
            item("6", "Dove", "Haarkur F", SHAMPOO, 3.9, 900),     # rating too low
        ])
        self.assertEqual(self.pick(cfg), ["1", "2", "4"])

    def test_one_product_per_line_and_per_type(self):
        """Owner 2026-12-09: Men Expert shower gels in a new scent every day, or four mousses a day, confuse buyers."""
        cfg = {**CFG, "groups": {"body": {"per_day": 3}, "hair": {"per_day": 3}},
               "shortlist": {**CFG["shortlist"], "per_day": 6, "type_per_day": 1, "line_repeat_days": 30}}
        db.upsert_products(self.conn, [
            item("d1", "MEN EXPERT", "Duschgel Hydra Power", "Duschgel", 4.8, 2000),
            item("d2", "MEN EXPERT", "Duschgel Barber Club", "Duschgel", 4.8, 1900),   # same line: not today
            item("o1", "MEN EXPERT", "Deo Roll-on Invincible", "Deo", 4.7, 1800),
            item("o2", "Rexona", "Deo Roll-on Clean", "Deo", 4.7, 1700),               # a second deo: not today
            item("m1", "Taft", "Schaumfestiger Power", "Haarstyling", 4.8, 900),
            item("m2", "got2b", "Schaumfestiger Locken", "Haarstyling", 4.8, 800),     # a second mousse: not today
            item("l1", "NIVEA", "Bodylotion Rose", "Bodylotion & Hautcreme", 4.6, 700),
        ])
        self.assertEqual(sorted(self.pick(cfg)), ["d1", "l1", "m1", "o1"])

    def test_one_shampoo_pair_a_day(self):
        cfg = {**CFG, "groups": {"hair": {"per_day": 3}},
               "shortlist": {**CFG["shortlist"], "type_per_day": 1, "line_repeat_days": 30}}
        db.upsert_products(self.conn, [
            item("s1", "Gliss", "Shampoo Total Repair", SHAMPOO, 4.8, 2000),
            item("c1", "Gliss", "Spülung Total Repair", "Conditioner", 4.8, 1900),
            item("s2", "Pantene", "Shampoo Repair", SHAMPOO, 4.7, 1500),
            item("c2", "Pantene", "Spülung Repair", "Conditioner", 4.7, 1400),
        ])
        picks = shortlist.pick(self.conn, cfg, check=safe)
        self.assertEqual([(p["product_id"], p.get("pair", {}).get("product_id")) for p in picks], [("s1", "c1")])

    def test_a_line_drafted_recently_waits(self):
        cfg = {**CFG, "groups": {"body": {"per_day": 3}},
               "shortlist": {**CFG["shortlist"], "line_repeat_days": 30}}
        db.upsert_products(self.conn, [item("d1", "MEN EXPERT", "Duschgel Hydra Power", "Duschgel", 4.8, 2000),
                                       item("d2", "MEN EXPERT", "Duschgel Barber Club", "Duschgel", 4.8, 1900),
                                       item("l1", "NIVEA", "Bodylotion Rose", "Bodylotion & Hautcreme", 4.6, 700)])
        draft = db.add_draft(self.conn, "dm", "d1", {"product": {"brand": "MEN EXPERT", "name": "Duschgel Hydra Power"}})
        self.assertEqual(self.pick(cfg), ["l1"])
        db.set_status(self.conn, draft, "rejected")   # a dropped scent does not block the others
        self.assertEqual(self.pick(cfg), ["d2", "l1"])

    def test_skips_recently_drafted(self):
        db.upsert_products(self.conn, [item("1", "Balea", "Haarkur", SHAMPOO), item("2", "Garnier", "Haarkur", SHAMPOO)])
        db.add_draft(self.conn, "dm", "1", {})
        self.assertEqual(self.pick(), ["2"])

    def test_daily_quota_per_group(self):
        brands = iter(f"B{i}" for i in range(100))
        rows = [item(f"h{i}", next(brands), f"Haarkur {i}", "Haarkur & Haarmaske", 4.8, 900 - i) for i in range(5)]
        rows += [item(f"b{i}", next(brands), f"Bodylotion {i}", "Bodylotion & Hautcreme", 4.7, 800 - i) for i in range(5)]
        rows += [item(f"e{i}", next(brands), f"Tagescreme {i}", "Gesichtspflege; Tagescreme", 4.8, 700 - i) for i in range(5)]
        db.upsert_products(self.conn, rows)
        self.assertEqual(self.pick(SHOP), ["h0", "h1", "h2", "b0", "b1", "e0"])

    def test_empty_group_is_filled_from_the_others(self):
        brands = iter(f"B{i}" for i in range(100))
        rows = [item(f"h{i}", next(brands), f"Haarkur {i}", SHAMPOO, 4.8, 900 - i) for i in range(8)]
        db.upsert_products(self.conn, rows)
        self.assertEqual(len(self.pick(SHOP)), 6)

    def test_extra_group_needs_very_good_ratings(self):
        db.upsert_products(self.conn, [
            item("ok", "A", "Tagescreme", "Gesichtspflege", 4.6, 150),
            item("low", "B", "Serum", "Gesichtspflege; Serum & Kur", 4.4, 5000),   # below 4.5★
            item("few", "C", "Nachtcreme", "Gesichtspflege", 4.9, 60),             # below 100 reviews
        ])
        self.assertEqual(self.pick(SHOP), ["ok"])

    def test_price_cap_and_gift_set_exception(self):
        db.upsert_products(self.conn, [
            item("dear", "A", "Haarkur Luxus", SHAMPOO, 4.9, 3000, price=24.95),
            item("gift", "B", "Geschenkset Haarpflege", "Geschenksets", 4.9, 3000, price=29.95),
        ])
        self.assertEqual(self.pick(SHOP), ["gift"])

    def test_cheaper_ranks_above_dearer_at_equal_reviews(self):
        db.upsert_products(self.conn, [
            item("dear", "A", "Haarkur 1", SHAMPOO, 4.7, 1000, price=14.95),
            item("cheap", "B", "Haarkur 2", SHAMPOO, 4.7, 1000, price=4.95),
        ])
        self.assertEqual(self.pick(SHOP), ["cheap", "dear"])

    def test_never_sold_types_are_left_out(self):
        db.upsert_products(self.conn, [
            item("brush", "B", "Haarbürste", "Haarpflege", 4.9, 3000),
            item("vit", "C", "Vitamin D3 Tabletten", "Vitamine", 4.9, 3000),
            item("perf", "D", "Eau de Parfum", "Parfum", 4.9, 3000),
            item("jl", "Jean&Len", "Haarparfum Rose", "Haarstyling", 4.9, 3000),
        ])
        self.assertEqual(self.pick(SHOP), ["jl"])

    def test_flammable_products_are_skipped(self):
        db.upsert_products(self.conn, [item("1", "A", "Haarkur", SHAMPOO), item("2", "B", "Haarkur", SHAMPOO)])
        self.assertEqual(self.pick(SHOP, check=lambda p: (p["product_id"] != "1", "flammable")), ["2"])

    def test_three_point_nine_is_never_sold(self):
        cfg = {**SHOP, "shortlist": {**SHOP["shortlist"], "min_rating": 4.0, "min_reviews": 10}}
        db.upsert_products(self.conn, [item("bad", "A", "Haarkur 1", "Haarkur & Haarmaske", 3.95, 5000),
                                       item("ok", "B", "Haarkur 2", "Haarkur & Haarmaske", 4.0, 12)])
        self.assertEqual(self.pick(cfg), ["ok"])

    def test_new_product_from_a_trusted_brand_is_the_daily_gacha_pick(self):
        cfg = {**SHOP, "shortlist": {**SHOP["shortlist"], "new_per_day": 1}}
        rated = [item(f"r{i}", "ISANA", f"Bodylotion {i}", "Bodylotion & Hautcreme", 4.6, 50 + i) for i in range(3)]
        new = item("new", "ISANA", "Haarkur Neu", "Haarkur & Haarmaske", None, 0, store="rossmann")
        unknown = item("unk", "NoName", "Haarkur Neu 2", "Haarkur & Haarmaske", None, 0)
        db.upsert_products(self.conn, rated + [new, unknown])
        picks = shortlist.pick(self.conn, cfg, check=safe)
        new_picks = [p for p in picks if p.get("is_new")]
        self.assertEqual([p["product_id"] for p in new_picks], ["new"])   # unknown brand is not trusted
        self.assertEqual(new_picks[0]["brand_rating"], 4.6)

    def test_at_most_one_new_product_a_day(self):
        cfg = {**SHOP, "shortlist": {**SHOP["shortlist"], "new_per_day": 1}}
        rated = [item(f"r{i}", "ISANA", f"Bodylotion {i}", "Bodylotion & Hautcreme", 4.7, 80) for i in range(3)]
        news = [item(f"n{i}", f"ISANA", f"Haarkur Neu {i}", "Haarkur & Haarmaske", None, 0) for i in range(4)]
        db.upsert_products(self.conn, rated + news)
        self.assertEqual(sum(1 for p in shortlist.pick(self.conn, cfg, check=safe) if p.get("is_new")), 1)

    def test_new_pick_uses_its_own_groups_slot(self):
        cfg = {**SHOP, "shortlist": {**SHOP["shortlist"], "new_per_day": 1}}
        brands = iter(f"B{i}" for i in range(100))
        rows = [item(f"h{i}", next(brands), f"Haarkur {i}", "Haarkur & Haarmaske", 4.8, 900 - i) for i in range(6)]
        rows += [item(f"b{i}", "Trusted", f"Bodylotion {i}", "Bodylotion & Hautcreme", 4.8, 800 - i) for i in range(2)]
        rows += [item(f"b{i}", next(brands), f"Bodylotion x{i}", "Bodylotion & Hautcreme", 4.7, 700 - i) for i in range(2, 6)]
        rows += [item(f"e{i}", next(brands), f"Tagescreme {i}", "Gesichtspflege", 4.8, 600 - i) for i in range(3)]
        rows += [item(f"t{i}", "Trusted", f"Duschgel {i}", "Duschgel", 4.7, 50) for i in range(2)]
        rows += [item("new", "Trusted", "Duschgel Neu", "Duschgel", None, 0)]
        db.upsert_products(self.conn, rows)
        picks = shortlist.pick(self.conn, cfg, check=safe)
        count = {g: sum(1 for p in picks if p["group"] == g) for g in ("hair", "body", "extra")}
        self.assertEqual(count, {"hair": 3, "body": 2, "extra": 1})   # SHOP quotas 3/2/1, new one inside body
        self.assertTrue(any(p.get("is_new") and p["group"] == "body" for p in picks))

    def test_one_shade_per_product(self):
        db.upsert_products(self.conn, [
            item("a", "Garnier", "Getönte Tagescreme BB 01 Light, 50 ml", "Gesichtspflege", 4.7, 6000),
            item("b", "Garnier", "Getönte Tagescreme BB 02 Medium, 50 ml", "Gesichtspflege", 4.7, 5900),
            item("c", "NYX", "Gesichtsmaske Hydro 01, 12 ml", "Gesichtspflege", 4.8, 1300),
        ])
        self.assertEqual(self.pick({**SHOP, "groups": {"extra": {"per_day": 2, "min_rating": 4.5, "min_reviews": 100}}}),
                         ["a", "c"])

    def test_weakly_rated_brand_gets_no_new_pick(self):
        rated = [item(f"r{i}", "Meh", f"Bodylotion {i}", "Bodylotion & Hautcreme", 4.1, 80) for i in range(3)]
        db.upsert_products(self.conn, rated + [item("n", "Meh", "Haarkur Neu", "Haarkur & Haarmaske", None, 0)])
        self.assertFalse(any(p.get("is_new") for p in shortlist.pick(self.conn, SHOP, check=safe)))

    def test_many_reviews_beat_few_perfect_ones(self):
        self.assertGreater(shortlist.score(4.6, 3000, "", []), shortlist.score(5.0, 31, "", []))


    def test_shampoo_goes_out_with_its_conditioner(self):
        db.upsert_products(self.conn, [
            item("s1", "Wahre Schätze", "Shampoo Traube Hydraboost, 300 ml", SHAMPOO, 4.8, 2000),
            item("c1", "Wahre Schätze", "Conditioner Traube Hydraboost, 250 ml", "Conditioner", 4.6, 300),
            item("c2", "Wahre Schätze", "Conditioner Honig Schätze, 250 ml", "Conditioner", 4.9, 900),
        ])
        picks = shortlist.pick(self.conn, {**SHOP, "groups": {"hair": {"per_day": 1}}}, limit=1, check=safe)
        self.assertEqual([p["product_id"] for p in picks], ["s1"])
        self.assertEqual(picks[0]["pair"]["product_id"], "c1")

    def test_shampoo_without_conditioner_is_sold_alone(self):
        db.upsert_products(self.conn, [item("s1", "A", "Shampoo Lonely Line, 300 ml", SHAMPOO, 4.9, 3000)])
        picks = shortlist.pick(self.conn, SHOP, check=safe)
        self.assertEqual([p["product_id"] for p in picks], ["s1"])
        self.assertNotIn("pair", picks[0])

    def test_picked_conditioner_brings_its_shampoo_first(self):
        db.upsert_products(self.conn, [
            item("c1", "Syoss", "Conditioner Intense Keratin, 250 ml", "Conditioner", 4.9, 3000),
            item("s1", "Syoss", "Shampoo Intense Keratin, 440 ml", SHAMPOO, 4.5, 200),
        ])
        picks = shortlist.pick(self.conn, SHOP, check=safe)
        self.assertEqual(len(picks), 1)          # one post, not two
        self.assertEqual((picks[0]["product_id"], picks[0]["pair"]["product_id"]), ("s1", "c1"))

    def test_two_in_one_needs_no_pair(self):
        db.upsert_products(self.conn, [item("x", "P", "Shampoo & Conditioner 2in1, 250 ml", "Conditioner; Shampoo")])
        self.assertEqual(self.pick(SHOP), ["x"])

    def test_pair_is_not_redrafted(self):
        db.upsert_products(self.conn, [
            item("s1", "N", "Shampoo Power Repair, 250 ml", SHAMPOO, 4.8, 900),
            item("c1", "N", "Conditioner Power Repair, 200 ml", "Conditioner", 4.7, 400),
        ])
        db.add_draft(self.conn, "dm", "s1", {"product": {"pair": {"store": "dm", "product_id": "c1"}}})
        self.assertEqual(self.pick(SHOP), [])

    def test_unsafe_twin_means_neither_goes_out(self):
        db.upsert_products(self.conn, [
            item("s1", "N", "Shampoo Power Repair, 250 ml", SHAMPOO, 4.8, 900),
            item("c1", "N", "Conditioner Power Repair, 200 ml", "Conditioner", 4.7, 400),
        ])
        self.assertEqual(self.pick(SHOP, check=lambda p: (p["product_id"] != "c1", "fire")), [])

    def test_conditioner_whose_shampoo_was_drafted_is_not_sold_alone(self):
        db.upsert_products(self.conn, [
            item("s1", "L'ORÉAL", "Shampoo Glycolic Gloss, 200 ml", SHAMPOO, 4.6, 900),
            item("c1", "L'ORÉAL", "Conditioner Glycolic Gloss, 150 ml", "Conditioner", 4.7, 800),
        ])
        db.add_draft(self.conn, "dm", "s1", {"product": {}})      # shampoo drafted alone earlier
        self.assertEqual(self.pick(SHOP), [])


GOOD_DRAFT = {
    "review_summary": "Review khen thơm.",
    "fit_for_vietnam": "Hợp tóc khô.",
    "labels": {
        "title": "Kem ủ tóc Balea Glow", "subtitle": "Dành cho tóc khô",
        "kind": "hair", "points": ["Ủ 5 phút sau khi gội", "Tóc mượt hơn"],
    },
    "captions": [
        {"style": "everyday story", "text": "Các babe ơi tuýp 200ml này thơm lắm nha 🥰"},
        {"style": "curiosity hook", "text": "Ủa sao thơm vậy nè? Review bên Đức bảo ủ 5 phút là tóc mềm hẳn."},
        {"style": "one-liner", "text": "Ơ sao giờ mình mới biết đến em này 😭"},
        {"style": "product highlights", "text": "Tuýp 200ml dùng cả tháng, tóc mượt mà không bết."},
    ],
}


class ImageLabelsTest(unittest.TestCase):
    def test_image_labels_new_shape(self):
        out = llm.image_labels(GOOD_DRAFT)
        self.assertEqual(out, {"title": "Kem ủ tóc Balea Glow", "subtitle": "Dành cho tóc khô",
                               "points": ["Ủ 5 phút sau khi gội", "Tóc mượt hơn"], "kind": "hair"})

    def test_image_labels_old_shape_maps_who_for_to_subtitle(self):
        out = llm.image_labels({"labels": {"title": "T", "hero": "Keratin", "who_for": "Dành cho x",
                                           "mode": "usage", "points": ["a", "b"]}})
        self.assertEqual(out, {"title": "T", "subtitle": "Dành cho x", "points": ["a", "b"], "kind": "other"})
        self.assertEqual(llm.image_labels({"labels": {"hero": "Keratin", "benefits": ["a"]}})["subtitle"], "Keratin")

    def test_bad_kind_is_a_warning_not_a_lost_draft(self):
        draft = {**GOOD_DRAFT, "labels": {**GOOD_DRAFT["labels"], "kind": "weird"}}
        self.assertEqual(llm.validate(draft), [])
        self.assertTrue(any(w.startswith("labels.kind must be") for w in llm.warnings(draft)))
        self.assertEqual(llm.image_labels(draft)["kind"], "other")

    def test_point_count_is_a_warning_and_clamped(self):
        draft = {**GOOD_DRAFT, "labels": {**GOOD_DRAFT["labels"], "points": ["a", "b", "c", "d"]}}
        self.assertEqual(llm.validate(draft), [])
        self.assertIn("labels.points must have 2–3 lines", llm.warnings(draft))
        self.assertEqual(llm.image_labels(draft)["points"], ["a", "b", "c"])

    def test_null_fields_do_not_crash(self):
        draft = {**GOOD_DRAFT, "labels": {"title": None, "subtitle": None, "kind": None, "points": None}}
        labels = llm.image_labels(draft)
        self.assertEqual((labels["title"], labels["subtitle"], labels["points"]), ("", "", []))
        self.assertIsInstance(llm.warnings(draft), list)
        self.assertEqual(llm.validate(draft), [])

    def test_warnings_title_too_long(self):
        draft = {**GOOD_DRAFT, "labels": {**GOOD_DRAFT["labels"], "title": "x" * 39}}
        self.assertTrue(any(w.startswith("label too long for the image") for w in llm.warnings(draft)))
        ok = {**GOOD_DRAFT, "labels": {**GOOD_DRAFT["labels"], "title": "x" * 38}}
        self.assertFalse(any(w.startswith("label too long") for w in llm.warnings(ok)))

    def test_prompt_picks_points_by_product_kind(self):
        for needle in ('"kind"', '"subtitle"', "hương đầu", "loại sản phẩm + hãng"):
            self.assertIn(needle, llm.USER_TEMPLATE)

    def test_card_shows_new_labels(self):
        card = discord.build_card(1, {"brand": "Balea", "name": "Kur", "rating": 4.1, "review_count": 9, "store": "dm"},
                                  {"shelf_eur": 2.75, "coupon_pct": 0, "cost_eur": 2.75, "sale_k": 115, "margin_k": 33},
                                  GOOD_DRAFT, [])
        desc = card["embeds"][0]["description"]
        self.assertIn("Kem ủ tóc Balea Glow", desc)
        self.assertIn("Dành cho tóc khô", desc)
        self.assertIn("▫️ Ủ 5 phút sau khi gội", desc)


class UnratedProductTest(unittest.TestCase):
    def test_card_and_prompt_work_without_a_rating(self):
        p = dict(product("1"), rating=None, review_count=0, is_new=True, brand_rating=4.61)
        card = discord.build_card(1, p, {"shelf_eur": 3.0, "coupon_pct": 0, "cost_eur": 3.0}, GOOD_DRAFT, [])
        rating = [f["value"] for f in card["embeds"][0]["fields"] if f["name"] == "Rating"][0]
        self.assertIn("🆕 chưa có đánh giá", rating)
        self.assertIn("4.61", rating)
        user = llm.build_messages(p, {}, [])[1]["content"]
        self.assertIn("no ratings yet (new product)", user)
        self.assertIn("chưa có (sản phẩm mới)", user)


class LlmOutputTest(unittest.TestCase):
    def test_good_draft_passes(self):
        self.assertEqual(llm.validate(GOOD_DRAFT), [])
        self.assertEqual(llm.warnings(GOOD_DRAFT), [])

    def test_comment_is_the_image_labels_with_the_pack_size(self):
        self.assertEqual(llm.product_info(GOOD_DRAFT, {"brand": "Balea", "name": "Haarkur Glow, 200 ml"}),
                         "Kem ủ tóc Balea Glow – 200ml\n• Ủ 5 phút sau khi gội\n• Tóc mượt hơn\n• Dành cho tóc khô")
        pair = {"name": "Shampoo Glow, 250 ml", "pair": {"name": "Spülung Glow, 200 ml"}}
        self.assertTrue(llm.product_info(GOOD_DRAFT, pair).startswith("Kem ủ tóc Balea Glow – gội 250ml + xả 200ml\n"))
        self.assertEqual(llm.product_info(GOOD_DRAFT, {"name": "Geschenkset 2tlg, 1 St"}).split("\n")[0],
                         "Kem ủ tóc Balea Glow")
        self.assertEqual(llm.product_info({}, {"brand": "Balea", "name": "Haarkur Glow, 200 ml"}),
                         "Balea Haarkur Glow, 200 ml")

    def test_pack_size(self):
        for name, size in [("Haarkur, 200 ml", "200ml"), ("Haarpuder VOLUMEN, 10 g", "10g"), ("Duschgel 3x250 ml", "3 x 250ml"),
                           ("Stift Set (2x4,8 g), 9,6 g", "9,6g"), ("Bodylotion, 1 l", "1l"), ("Set 2tlg, 1 St", "")]:
            self.assertEqual(llm.pack_size(name), size, name)

    def test_card_shows_the_comment_and_stays_under_discords_limit(self):
        from babebasket import discord

        long = {**GOOD_DRAFT, "captions": [{"style": "s", "text": "x" * 1400}] * 4}
        card = discord.build_card(1, product("1"), {"shelf_eur": 3.0, "coupon_pct": 0, "cost_eur": 3.0}, long,
                                  ["w" * 900])
        fields = {f["name"]: f["value"] for f in card["embeds"][0]["fields"]}
        self.assertEqual(fields["💬 Bình luận dưới bài (Threads, Facebook)"],
                         llm.product_info(GOOD_DRAFT, product("1")))
        text = sum(len(str(v)) for e in card["embeds"] for v in
                   [e.get("title", ""), e.get("description", "")] + [f["name"] + f["value"] for f in e.get("fields", [])])
        self.assertLessEqual(text, 6000)

    def test_forbidden_word_and_llm_prices_are_caught(self):
        bad = {**GOOD_DRAFT, "captions": [{"style": "a", "text": "Tiết kiệm tiền nha"},
                                          {"style": "b", "text": "Chỉ 120k thôi"},
                                          {"style": "c", "text": "Giá 2,75 €"},
                                          {"style": "d", "text": "Chỉ 325🐠/hũ"},
                                          {"style": "e", "text": "Chỉ {PRICE} thôi"}]}
        problems = llm.validate(bad)
        self.assertIn("caption 1 uses 'tiền'", problems)
        for i in (2, 3, 4, 5):
            self.assertIn(f"caption {i} mentions a price; captions must not contain prices", problems)

    def test_selling_words_are_refused(self):
        for text in ["Order sốp nha", "Inbox sốp liền nha", "Hàng về sau 3–4 tuần", "cọc 50% thôi",
                     "các bà nhắn sốp nha", "đặt hàng sớm nha", "chốt đơn liền", "pre-order đợt này"]:
            bad = {**GOOD_DRAFT, "captions": [{"style": "everyday story", "text": text}] * 3}
            self.assertTrue(any("selling word" in p for p in llm.validate(bad)), text)

    def test_weather_and_cities_are_refused(self):
        for text in ["Hà Nội mấy hôm nay hanh khô quá", "Trời nóng thế này", "mùa đông da khô",
                     "Sài Gòn nắng gắt", "thời tiết thất thường"]:
            bad = {**GOOD_DRAFT, "captions": [{"style": "everyday story", "text": text}] * 3}
            self.assertTrue(any("no weather" in p for p in llm.validate(bad)), text)

    def test_sun_care_can_still_talk_about_sun(self):
        ok = {**GOOD_DRAFT, "captions": [{"style": "everyday story", "text": "Kem chống nắng nhẹ tênh, đi nắng cả ngày"}] * 3}
        self.assertEqual(llm.validate(ok), [])

    def test_prompt_has_no_city_or_season(self):
        user = llm.build_messages(product("1"), {}, [])[1]["content"]
        self.assertNotIn("Hà Nội", user)
        self.assertNotIn("mùa ở", user)

    def test_shop_slang_is_allowed(self):
        ok = {**GOOD_DRAFT, "captions": [{"style": "everyday story",
                                          "text": "Đúng là chân ái, cứu cánh cho tóc khô, review khen nức nở, xịn sò ghê"}] * 3}
        self.assertEqual(llm.validate(ok), [])

    def test_one_liner_must_be_one_short_sentence(self):
        long = {**GOOD_DRAFT, "captions": GOOD_DRAFT["captions"][:2] + [
            {"style": "one-liner", "text": "Ơ sao giờ mình mới biết. Em này cấp ẩm cực tốt luôn á các bà ơi."}]}
        self.assertTrue(any("one-liner" in p for p in llm.validate(long)))
        self.assertEqual(llm.validate(GOOD_DRAFT), [])

    def test_captions_end_with_an_emoji_not_a_full_stop(self):
        draft = {"captions": [{"text": "Tóc mềm mượt hẳn."}, {"text": "Thơm lắm nha 🥰"}, {"text": "Đợi đã..."},
                              {"text": "Dùng là mê.  "}]}
        texts = [c["text"] for c in llm.soften_endings(draft)["captions"]]
        self.assertEqual(texts[0], "Tóc mềm mượt hẳn 🥰")
        self.assertEqual(texts[1], "Thơm lắm nha 🥰")       # already ends with an emoji
        self.assertEqual(texts[2], "Đợi đã...")              # an ellipsis is fine
        self.assertEqual(texts[3], "Dùng là mê ✨")
        self.assertIn("KHÔNG kết thúc bằng dấu chấm", llm.build_messages(product("1"), {}, [])[0]["content"])

    def test_shampoo_labels_skip_usage(self):
        user = llm.build_messages(product("1"), {}, [])[1]["content"]
        self.assertIn("dầu gội / dầu xả / bộ gội + xả: KHÔNG ghi cách dùng", user)

    def test_prompt_asks_for_four_distinct_strategies_without_sales_talk(self):
        msgs = llm.build_messages(product("1"), {}, [])
        system, user = msgs[0]["content"], msgs[1]["content"]
        for style in ("relatable situation", "curiosity hook", "beauty tip", "sensory story", "one-liner"):
            self.assertIn(style, user)
        self.assertNotIn("product highlights", user)
        self.assertNotIn("engagement question", user)
        self.assertNotIn("cọc 50%", system)
        self.assertIn("comment", system)

    def test_owner_writing_guide_is_in_the_system_prompt(self):
        system = llm.build_messages(product("1"), {}, [])[0]["content"]
        self.assertIn("STOP REPEATING THE SAME CAPTION STRUCTURE", system)
        self.assertTrue(system.rstrip().endswith("Chỉ trả về JSON hợp lệ, không có chữ nào khác."))
        self.assertIn("luật ở trên thắng", system)

    def test_more_than_one_overused_opening_is_refused(self):
        caps = [{"style": "a", "text": "Bà nào da khô thì thử nha 🥰"},
                {"style": "b", "text": "Em này thơm lắm luôn 💖"},
                {"style": "c", "text": "Rửa tay cả chục lần một ngày =)))) 🥹"}]
        self.assertTrue(any("overused" in p for p in llm.validate({**GOOD_DRAFT, "captions": caps})))
        caps[1]["text"] = "Mùi hoa trắng ngọt dịu 🌸"
        self.assertFalse(any("overused" in p for p in llm.validate({**GOOD_DRAFT, "captions": caps})))

    def test_weight_loss_words_are_refused(self):
        for text in ["Giúp giảm cân nhanh", "đốt mỡ bụng", "giảm  mỡ hiệu quả", "tan mỡ", "Weight loss"]:
            bad = {**GOOD_DRAFT, "captions": [{"style": "a", "text": text}] * 3}
            self.assertTrue(any("sensitive word" in p for p in llm.validate(bad)), text)
        ok = {**GOOD_DRAFT, "captions": [{"style": "a", "text": "Giữ dáng nhẹ nhàng, cảm giác no lâu"}] * 3}
        self.assertEqual(llm.validate(ok), [])

    def test_prompt_describes_the_audience(self):
        system = llm.build_messages(product("1"), {}, [])[0]["content"]
        self.assertIn("học sinh cấp 3", system)
        self.assertIn("giảm cân", system)   # named as a forbidden word

    def test_sizes_are_not_mistaken_for_prices(self):
        ok = {**GOOD_DRAFT, "captions": [{"style": "a", "text": "Hũ 400ml, 10% Glycerin, 3.600 đánh giá 4.8 sao"}] * 3}
        self.assertEqual(llm.validate(ok), [])

    def test_draft_has_no_price_in_captions(self):
        from babebasket import cli

        with mock.patch.object(cli, "enrich", return_value=({}, [])), \
                mock.patch.object(llm, "draft_post", return_value=dict(GOOD_DRAFT)):
            payload = cli.make_draft(product("1"), CFG)
        self.assertEqual(payload["draft"]["captions"], GOOD_DRAFT["captions"])

    def test_parse_json_reply_with_code_fence(self):
        self.assertEqual(llm.parse_json_reply('Here:\n```json\n{"a": 1}\n```'), {"a": 1})

    def test_supplement_note_added(self):
        p = product("1")
        msgs = llm.build_messages(p, {"breadcrumbs": ["Gesundheit", "Nahrungsergänzungsmittel"]}, [])
        self.assertIn("thực phẩm chức năng", msgs[1]["content"])
        self.assertIn("KHÔNG ghi giá", msgs[0]["content"])
        self.assertNotIn("{PRICE}", msgs[0]["content"])


class DiscordTest(unittest.TestCase):
    def test_card_shape(self):
        q = pricing.quote(2.75, "dm", CFG)
        card = discord.build_card(7, product("1"), q, GOOD_DRAFT, ["caption 2 has no price"])
        embed = card["embeds"][0]
        self.assertIn("Draft #7", card["content"])
        self.assertIn("📷 đổi ảnh sản phẩm gốc: bấm 📷", card["content"])
        self.assertIn("Kiểu ảnh: 🏪 trong cửa hàng", card["content"])
        self.assertIn("1️⃣", embed["description"])
        self.assertLessEqual(len(embed["description"]), 4096)
        self.assertEqual(embed["image"]["url"], "https://img")
        self.assertTrue(any(f["name"] == "⚠️ Check" for f in embed["fields"]))
        self.assertTrue(all(v is not None for v in embed.values()))

    def _decide(self, reactions, owners=()):
        def fake(channel, message, emoji):
            return reactions.get(emoji, [{"id": "bot", "bot": True}])
        counts = {"reactions": [{"emoji": {"name": e}, "count": 1 + len(u)} for e, u in reactions.items()]}
        with mock.patch.object(discord, "reactors", side_effect=fake), \
                mock.patch.object(discord, "_call", return_value=counts):
            return discord.read_decision("c", "m", 4, list(owners))

    def test_undecided_when_only_bot_reacted(self):
        self.assertIsNone(self._decide({}))

    def test_photo_tap_uses_the_caption_decision_read(self):
        owner = [{"id": "42"}]
        for emoji in ("📷", "🖼️"):
            with self.subTest(emoji=emoji):
                self.assertEqual(self._decide({emoji: owner}, ["42"]), {"status": "pending", "photo": True})
                self.assertTrue(self._decide({emoji: owner, "✅": owner}, ["42"])["photo"])
        self.assertFalse(self._decide({"❌": owner}, ["42"])["photo"])

    def test_approve_with_caption(self):
        owner = [{"id": "42"}]
        self.assertEqual(self._decide({"✅": owner, "3️⃣": owner}, ["42"])["caption"], 3)

    def test_approve_without_number_defaults_to_first(self):
        decision = self._decide({"✅": [{"id": "42"}]})
        self.assertEqual(decision["caption"], 1)
        self.assertIsNone(decision["style"])
        self.assertFalse(decision["multiple_styles"])

    def test_multiple_style_taps_follow_the_emoji_order(self):
        owner = [{"id": "42"}]
        decision = self._decide({"✅": owner, "🫧": owner, "🎨": owner}, ["42"])
        self.assertEqual(decision["style"], "k1")
        self.assertTrue(decision["multiple_styles"])

    def test_reads_style_added_by_owner_on_an_old_card(self):
        reactions = {"reactions": [{"emoji": {"name": "✅"}, "count": 2, "me": True},
                                   {"emoji": {"name": "🫧"}, "count": 1, "me": False},
                                   {"emoji": {"name": "🎨"}, "count": 1, "me": True}]}
        with mock.patch.object(discord, "_call", return_value=reactions), \
                mock.patch.object(discord, "reactors", return_value=[{"id": "42"}]) as reactors:
            decision = discord.read_decision("c", "m", 4, ["42"])
        self.assertEqual(decision["style"], "k4")
        self.assertFalse(decision["multiple_styles"])
        self.assertEqual([c.args[-1] for c in reactors.call_args_list], ["✅", "🫧"])

    def test_reject_wins(self):
        owner = [{"id": "42"}]
        self.assertEqual(self._decide({"✅": owner, "❌": owner})["status"], "rejected")

    def test_other_users_ignored_when_owner_set(self):
        self.assertIsNone(self._decide({"✅": [{"id": "99"}]}, ["42"]))


class RossmannTest(unittest.TestCase):
    def test_robots_rules(self):
        self.assertTrue(rossmann.allowed("https://www.rossmann.de/de/pflege-und-duft/haare/c/olcat2_1"))
        self.assertTrue(rossmann.allowed("https://www.rossmann.de/de/pflege-und-duft/haare/c/olcat2_1?pageIndex=2"))
        self.assertFalse(rossmann.allowed("https://www.rossmann.de/de/search/?text=balea"))
        self.assertFalse(rossmann.allowed("https://www.rossmann.de/de/haare/c/x?sort=price"))
        self.assertFalse(rossmann.allowed("https://example.com/de/x"))

    def test_parse_json_ld_item_list(self):
        page = """<script type="application/ld+json">{"@context":"https://schema.org","@type":"ItemList",
        "itemListElement":[{"@type":"ListItem","item":{"@type":"Product","name":"Haarkur","sku":"123",
        "brand":{"@type":"Brand","name":"Isana"},"image":["https://img/1.jpg"],"url":"/de/p/123",
        "offers":{"@type":"Offer","price":"1.95","priceCurrency":"EUR"},
        "aggregateRating":{"ratingValue":"4.5","reviewCount":"88"}}}]}</script>"""
        rows = rossmann.parse_page(page)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["brand"], r["price_eur"], r["rating"], r["review_count"]), ("Isana", 1.95, 4.5, 88))
        self.assertEqual(r["product_url"], "https://www.rossmann.de/de/p/123")


if __name__ == "__main__":
    unittest.main()


def _rossmann_category_page(products, grid_eans, split_at=None):
    """Minimal Next.js category page: grid tiles + flight data, like rossmann.de (Nov 2026)."""
    flight = 'fe:["$","div",null,{"children":[' + ",".join(
        json.dumps(["$", "$L100", None, {"product": p}]) for p in products
    ) + "]}]\n"
    chunks = [flight] if split_at is None else [flight[:split_at], flight[split_at:]]
    scripts = "".join(f"<script>self.__next_f.push({json.dumps([1, c])})</script>" for c in chunks)
    tiles = "".join(f'<div class="shadow-multi" data-item-enabled="true" data-item-ean="{e}"></div>' for e in grid_eans)
    return f'<div data-testid="search-products">{tiles}</div>{scripts}'


def _tile(ean, name="Haarkur", count=12, average=4.6, size="200 ml"):
    return {
        "ean": ean, "dan": "1", "productUrl": f"https://www.rossmann.de/de/x/p/{ean}", "name": name,
        "brandName": "Isana", "size": {"sizeText": size} if size else "$undefined",
        "price": {"retail": {"amount": 1.95, "currency": "EUR"}, "strikethrough": "$undefined",
                  "basePriceText": "(1 L = 9,75 €)"},
        "image": {"url": f"https://img/{ean}.png"}, "rating": {"average": average, "count": count},
    }


class RossmannNextPageTest(unittest.TestCase):
    def test_grid_tiles(self):
        page = _rossmann_category_page([_tile("111"), _tile("222", count=0, size=None)], ["111", "222"])
        rows = rossmann.parse_page(page, "T")
        self.assertEqual([r["product_id"] for r in rows], ["111", "222"])
        a, b = rows
        self.assertEqual((a["brand"], a["name"], a["price_eur"], a["unit_price"]), ("Isana", "Haarkur, 200 ml", 1.95, "1 L = 9,75 €"))
        self.assertEqual((a["rating"], a["review_count"], a["gtin"]), (4.6, 12, "111"))
        self.assertEqual((a["image_url"], a["product_url"]), ("https://img/111.png", "https://www.rossmann.de/de/x/p/111"))
        self.assertEqual((b["name"], b["rating"], b["review_count"]), ("Haarkur", None, 0))

    def test_only_grid_products_in_grid_order(self):
        page = _rossmann_category_page([_tile("111"), _tile("999"), _tile("222")], ["222", "111"])
        self.assertEqual([r["product_id"] for r in rossmann.parse_page(page)], ["222", "111"])

    def test_product_split_across_flight_chunks(self):
        page = _rossmann_category_page([_tile("111")], ["111"], split_at=60)
        self.assertEqual(len(rossmann.parse_page(page)), 1)

    def test_product_page_json_ld_gets_gtin_from_sku(self):
        page = ('<script type="application/ld+json">{"@type":"Product","name":"Badekristalle","sku":"4008233129761",'
                '"brand":{"name":"Kneipp"},"offers":{"price":0.95}}</script>')
        (r,) = rossmann.parse_page(page)
        self.assertEqual((r["gtin"], r["price_eur"]), ("4008233129761", 0.95))

    @unittest.skipUnless((ROOT / "rossmann_probe" / "category.html").exists(), "no saved probe page")
    def test_saved_probe_category_page(self):
        page = (ROOT / "rossmann_probe" / "category.html").read_text()
        if "Client Challenge" in page[:5000]:
            self.skipTest("saved page is the challenge page")
        rows = rossmann.parse_page(page)
        self.assertTrue(rows)
        for r in rows:
            self.assertTrue(r["gtin"].isdigit() and r["name"] and r["price_eur"] and r["product_url"].startswith(rossmann.SITE))


def _png(color=(40, 90, 200), size=(300, 400)) -> bytes:
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


IMAGE_PAYLOAD = {
    "product": {"store": "dm", "product_id": "1", "brand": "Mixa", "name": "Urea", "image_url": "https://img/1.png"},
    "draft": GOOD_DRAFT,
}


class BuildImageTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path

        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "images" / "draft-1.jpg"
        self.gen_calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def _gen(self, result):
        def gen(packshot, product, cfg, **kw):
            self.gen_calls.append(product["product_id"])
            self.gen_kwargs = kw
            return result
        return gen

    def test_build_image_uses_scene(self):
        from babebasket import cli, postimage

        payload = dict(IMAGE_PAYLOAD)
        with mock.patch.object(postimage, "render", wraps=postimage.render) as render:
            path = cli.build_image(payload, self.out, {}, fetch_bytes=lambda url: _png(), gen=self._gen(_png()))
        self.assertEqual(self.gen_kwargs["style"], "k0")
        self.assertEqual(render.call_args.args[1], cli.labels_for(payload))
        self.assertEqual(path, str(self.out))
        self.assertTrue(self.out.exists())
        self.assertEqual((payload["image_path"], payload["image_source"]), (str(self.out), "gemini"))

    def test_build_image_keeps_the_raw_scene_and_passes_the_fix(self):
        from pathlib import Path

        from babebasket import cli

        payload = dict(IMAGE_PAYLOAD)
        cli.build_image(payload, self.out, {}, fetch_bytes=lambda url: _png(),
                        gen=self._gen(_png((9, 9, 9), (928, 1152))), feedback="brighter", previous=b"prev")
        self.assertEqual(self.gen_kwargs, {"style": "k0", "feedback": "brighter", "previous": b"prev"})
        self.assertTrue(Path(payload["scene_path"]).exists())
        self.assertNotEqual(payload["scene_path"], payload["image_path"])

    def test_build_image_without_fix_passes_only_style(self):
        from babebasket import cli

        cli.build_image(dict(IMAGE_PAYLOAD), self.out, {}, fetch_bytes=lambda url: _png(), gen=self._gen(None))
        self.assertEqual(self.gen_kwargs, {"style": "k0"})

    def test_build_image_uses_clean_render_for_k1(self):
        from babebasket import cli, postimage

        payload = dict(IMAGE_PAYLOAD, style="k1")
        with mock.patch.object(postimage, "render") as render, \
                mock.patch.object(postimage, "render_clean", wraps=postimage.render_clean) as clean:
            cli.build_image(payload, self.out, {}, fetch_bytes=lambda url: _png(), gen=self._gen(_png()))
        self.assertEqual(self.gen_kwargs, {"style": "k1"})
        render.assert_not_called()
        clean.assert_called_once()

    def test_build_image_passes_the_scent_for_k1_only(self):
        from babebasket import cli

        product = dict(IMAGE_PAYLOAD["product"], name="Handcreme Orchidee, 75 ml")
        detail = {"description": "Mit dem zarten Duft von Vanille."}
        cli.build_image(dict(IMAGE_PAYLOAD, product=product, detail=detail, style="k1"), self.out, {},
                        fetch_bytes=lambda url: _png(), gen=self._gen(None))
        self.assertEqual(self.gen_kwargs["scent"], ["orchid flowers"])   # the name names it: the text waits
        cli.build_image(dict(IMAGE_PAYLOAD, product=product, detail=detail), self.out, {},
                        fetch_bytes=lambda url: _png(), gen=self._gen(None))
        self.assertNotIn("scent", self.gen_kwargs)

    def test_build_image_fallback_when_scene_none(self):
        from babebasket import cli, postimage

        payload = dict(IMAGE_PAYLOAD, style="k1")
        with mock.patch.object(postimage, "render", wraps=postimage.render) as render:
            cli.build_image(payload, self.out, {}, fetch_bytes=lambda url: _png(), gen=self._gen(None))
        self.assertEqual(render.call_args.args[1], cli.labels_for(payload))
        self.assertEqual(payload["image_source"], "fallback")
        self.assertTrue(self.out.exists())

    def test_build_image_fallback_when_scene_is_not_an_image(self):
        from babebasket import cli

        payload = dict(IMAGE_PAYLOAD)
        cli.build_image(payload, self.out, {}, fetch_bytes=lambda url: _png(), gen=self._gen(b"not an image"))
        self.assertEqual(payload["image_source"], "fallback")

    def test_build_image_packshot_download_fails(self):
        from babebasket import cli

        def fail(url):
            raise RuntimeError("HTTP 404")

        payload = dict(IMAGE_PAYLOAD)
        self.assertIsNone(cli.build_image(payload, self.out, {}, fetch_bytes=fail, gen=self._gen(_png())))
        self.assertEqual(self.gen_calls, [])
        self.assertNotIn("image_path", payload)

    def test_build_image_without_image_url(self):
        from babebasket import cli

        payload = {**IMAGE_PAYLOAD, "product": {**IMAGE_PAYLOAD["product"], "image_url": ""}}
        self.assertIsNone(cli.build_image(payload, self.out, {}, fetch_bytes=lambda url: _png(), gen=self._gen(_png())))

    def test_set_payload_roundtrip(self):
        conn = db.connect(":memory:")
        draft_id = db.add_draft(conn, "dm", "1", {"a": 1})
        db.set_payload(conn, draft_id, {"a": 2, "image_path": "x.jpg"})
        row = db.drafts(conn, "drafted")[0]
        self.assertEqual(json.loads(row["payload"]), {"a": 2, "image_path": "x.jpg"})


CARD_PRODUCT = {"brand": "Balea", "name": "Kur", "rating": 4.1, "review_count": 9, "store": "dm",
                "image_url": "https://img/pack.png", "product_url": "https://www.dm.de/p/1"}
CARD_QUOTE = {"shelf_eur": 2.75, "coupon_pct": 0, "cost_eur": 2.75, "sale_k": 115, "margin_k": 33}


class DiscordImageTest(unittest.TestCase):
    def test_card_uses_attachment_when_image(self):
        card = discord.build_card(1, CARD_PRODUCT, CARD_QUOTE, GOOD_DRAFT, [], has_image=True)
        self.assertEqual(card["embeds"][0]["image"], {"url": "attachment://post.jpg"})
        self.assertEqual(card["attachments"], [{"id": 0, "filename": "post.jpg"}])

    def test_card_uses_packshot_without_image(self):
        card = discord.build_card(1, CARD_PRODUCT, CARD_QUOTE, GOOD_DRAFT, [])
        self.assertEqual(card["embeds"][0]["image"], {"url": "https://img/pack.png"})
        self.assertNotIn("attachments", card)

    def test_multipart_body(self):
        from babebasket import http

        body, ctype = http.encode_multipart({"payload_json": '{"a":1}'}, [("files[0]", "post.jpg", b"\xff\xd8JPEG", "image/jpeg")])
        boundary = ctype.split("boundary=")[1]
        self.assertTrue(ctype.startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="payload_json"', body)
        self.assertIn(b'name="files[0]"; filename="post.jpg"', body)
        self.assertIn(b"\xff\xd8JPEG", body)
        self.assertTrue(body.rstrip().endswith(f"--{boundary}--".encode()))

    def test_post_card_uploads_file(self):
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".jpg") as f:
            f.write(b"\xff\xd8x")
            f.flush()
            with mock.patch.object(discord, "request_multipart", return_value={"id": "m1"}) as up, \
                 mock.patch.object(discord, "_call") as call, mock.patch.object(discord.time, "sleep"):
                mid = discord.post_card("c1", {"content": "x"}, 2, image_path=f.name)
        self.assertEqual(mid, "m1")
        kwargs = up.call_args.kwargs
        self.assertEqual(kwargs["files"][0][:2], ("files[0]", "post.jpg"))
        self.assertEqual(json.loads(kwargs["fields"]["payload_json"]), {"content": "x"})
        self.assertEqual([c.args[1].split("/")[-2] for c in call.call_args_list],
                         [discord._emoji(e) for e in ("1️⃣", "2️⃣", "✅", "❌", "🏪", "🎨", "🤲", "🫧", "📷")])


class PostResilienceTest(unittest.TestCase):
    def _payload(self, image_path):
        return {"product": CARD_PRODUCT, "quote": CARD_QUOTE, "draft": GOOD_DRAFT, "warnings": [], "image_path": image_path}

    def test_upload_failure_falls_back_to_card_without_image(self):
        import tempfile
        from babebasket import cli

        conn = db.connect(":memory:")
        with tempfile.NamedTemporaryFile(suffix=".jpg") as f:
            draft_id = db.add_draft(conn, "dm", "1", self._payload(f.name))
            calls = []

            def post_card(channel, card, n, image_path=None):
                calls.append(image_path)
                if image_path:
                    raise RuntimeError("HTTP 400")
                return "m2"

            with mock.patch.object(discord, "post_card", side_effect=post_card), mock.patch.object(cli.time, "sleep"):
                cli.cmd_post({"discord": {"channel_id": "c"}}, conn)
        self.assertEqual(calls, [f.name, None])
        row = conn.execute("SELECT status, discord_message_id FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        self.assertEqual((row["status"], row["discord_message_id"]), ("pending", "m2"))

    def test_one_failing_draft_does_not_stop_the_rest(self):
        from babebasket import cli

        conn = db.connect(":memory:")
        db.add_draft(conn, "dm", "1", self._payload(None))
        second = db.add_draft(conn, "dm", "2", self._payload(None))
        results = iter([RuntimeError("HTTP 500"), "m2"])

        def post_card(channel, card, n, image_path=None):
            r = next(results)
            if isinstance(r, Exception):
                raise r
            return r

        with mock.patch.object(discord, "post_card", side_effect=post_card), mock.patch.object(cli.time, "sleep"):
            with self.assertRaises(RuntimeError):   # the run reports the failed card at the end ...
                cli.cmd_post({"discord": {"channel_id": "c"}}, conn)
        row = conn.execute("SELECT status FROM drafts WHERE id = ?", (second,)).fetchone()
        self.assertEqual(row["status"], "pending")   # ... after still sending the others

    def test_multipart_retries_429(self):
        import io
        import urllib.error
        from babebasket import http

        err = urllib.error.HTTPError("u", 429, "rate", {"Retry-After": "0.01"}, io.BytesIO(b"{}"))
        ok = mock.MagicMock()
        ok.__enter__.return_value.read.return_value = b'{"id": "m1"}'
        with mock.patch.object(http.urllib.request, "urlopen", side_effect=[err, ok]) as op, \
             mock.patch.object(http.time, "sleep"):
            out = http.request_multipart("https://x", fields={"a": "1"}, files=[])
        self.assertEqual((out, op.call_count), ({"id": "m1"}, 2))
        self.assertTrue(all(call.args[0].get_method() == "POST" for call in op.call_args_list))


class StoreBadgeTest(unittest.TestCase):
    def _card(self, store):
        return discord.build_card(5, {**CARD_PRODUCT, "store": store}, CARD_QUOTE, GOOD_DRAFT, [])

    def test_dm_badge(self):
        card = self._card("dm")
        self.assertIn("🟦 DM", card["content"])
        self.assertIn({"name": "Nguồn", "value": "🟦 DM", "inline": True}, card["embeds"][0]["fields"])

    def test_rossmann_badge(self):
        card = self._card("rossmann")
        self.assertIn("🟥 ROSSMANN", card["content"])
        self.assertIn({"name": "Nguồn", "value": "🟥 ROSSMANN", "inline": True}, card["embeds"][0]["fields"])
        self.assertEqual(card["embeds"][0]["color"], discord.STORE_COLORS["rossmann"])


ROSSMANN_PRODUCT = {
    "store": "rossmann", "product_id": "4262569110125", "gtin": "4262569110125", "brand": "Haarwald",
    "name": "Styling Powder, 20 g", "price_eur": 9.99, "unit_price": "1 kg = 499,50 €", "rating": 4.6,
    "review_count": 40, "categories": "", "image_url": "https://www.rossmann.de/media-neu/x.png",
    "product_url": "https://www.rossmann.de/de/p/4262569110125",
}


class RossmannFlowTest(unittest.TestCase):
    def test_prompt_builds_without_dm_details(self):
        from babebasket import cli

        detail, reviews = cli.enrich(dict(ROSSMANN_PRODUCT))
        messages = llm.build_messages(ROSSMANN_PRODUCT, detail, reviews)
        self.assertIn("Haarwald", messages[1]["content"])
        self.assertIn("rossmann", messages[1]["content"])

    def test_card_and_image_for_rossmann(self):
        import tempfile
        from pathlib import Path
        from babebasket import cli

        quote = pricing.quote(ROSSMANN_PRODUCT["price_eur"], "rossmann", CFG)
        card = discord.build_card(9, ROSSMANN_PRODUCT, quote, GOOD_DRAFT, [], has_image=True)
        self.assertIn("🟥 ROSSMANN", card["content"])
        with tempfile.TemporaryDirectory() as d:
            payload = {"product": dict(ROSSMANN_PRODUCT), "draft": GOOD_DRAFT}
            path = cli.build_image(payload, Path(d) / "r.jpg", {}, fetch_bytes=lambda url: _png(),
                                   gen=lambda *args, **kwargs: None)
            self.assertTrue(Path(path).exists())


class TryRossmannTest(unittest.TestCase):
    def test_product_from_saved_page(self):
        import tempfile
        from pathlib import Path
        from babebasket import cli

        page = _rossmann_category_page([_tile("111"), _tile("222", name="Kur")], ["111", "222"])
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "category.html"
            f.write_text(page)
            self.assertEqual(cli.rossmann_product(f, "222")["name"], "Kur, 200 ml")
            self.assertEqual(cli.rossmann_product(f, None)["product_id"], "111")
            with self.assertRaises(SystemExit):
                cli.rossmann_product(f, "999")


class NoReviewsTest(unittest.TestCase):
    def test_prompt_forbids_invented_reviews_when_none(self):
        content = llm.build_messages(ROSSMANN_PRODUCT, {"claims": [], "breadcrumbs": [], "description": ""}, [])[1]["content"]
        self.assertIn(llm.NO_REVIEWS_NOTE.split("{rating}")[0].strip(), content)
        self.assertIn(llm.NO_DETAILS_NOTE.strip(), content)
        self.assertIn("4.6/5 (40 lượt đánh giá)", content)

    def test_prompt_unchanged_when_reviews_exist(self):
        review = {"rating": 5, "title": "Top", "text": "Super", "reviewer": "A", "incentivized": False}
        detail = {"claims": ["pflegt"], "breadcrumbs": ["Haare"], "description": "Eine Kur"}
        content = llm.build_messages(ROSSMANN_PRODUCT, detail, [review])[1]["content"]
        self.assertNotIn(llm.NO_REVIEWS_NOTE.split("{rating}")[0].strip(), content)
        self.assertNotIn(llm.NO_DETAILS_NOTE.strip(), content)

    def test_card_warns_when_drafted_without_reviews(self):
        self.assertIn(llm.NO_REVIEWS_WARNING, llm.warnings(GOOD_DRAFT, had_reviews=False))
        self.assertNotIn(llm.NO_REVIEWS_WARNING, llm.warnings(GOOD_DRAFT))


class RossmannNameSizeTest(unittest.TestCase):
    def test_size_not_repeated_when_name_has_it(self):
        page = _rossmann_category_page([_tile("111", name="Professional Plex Shampoo, 250ml", size="250 ml")], ["111"])
        self.assertEqual(rossmann.parse_page(page)[0]["name"], "Professional Plex Shampoo, 250ml")

    def test_size_added_when_missing(self):
        page = _rossmann_category_page([_tile("111", name="Plex Maske", size="125 ml")], ["111"])
        self.assertEqual(rossmann.parse_page(page)[0]["name"], "Plex Maske, 125 ml")


class ScentPropsTest(unittest.TestCase):
    def test_props_follow_the_name_then_the_shop_text(self):
        from babebasket.scene import scent_props

        self.assertEqual(scent_props({"name": "Handcreme Orange & Vanille, 75 ml"}),
                         ["fresh orange and mandarin slices", "vanilla pods and vanilla flowers"])
        self.assertEqual(scent_props({"name": "Handcreme Granatapfel"}), ["pomegranate halves and seeds"])
        self.assertEqual(scent_props({"name": "Handcreme Rosemary & Ginger"}),
                         ["rosemary sprigs", "fresh ginger root"])
        # the name wins: an oil in the description does not join in
        self.assertEqual(scent_props({"name": "Handcreme Orchidee"}, {"description": "mit Mandelöl"}), ["orchid flowers"])
        # no scent in the name: the shop text's "...duft" word comes first, ahead of an oil
        self.assertEqual(scent_props({"name": "Bodylotion straffend"},
                                     {"description": "Mit Mandelöl. Der fruchtige Zitrusduft belebt."}),
                         ["fresh orange and mandarin slices", "almonds"])

    def test_a_chocolate_cookie_is_one_whole_cookie(self):
        """Owner 2026-12-10: show the cookie whole (or bitten), not chocolate bits and crumbs."""
        from babebasket.scene import scent_props

        dark = scent_props({"name": "Duschgel Dark Chocolate Cookie, 250 ml"})
        self.assertEqual(len(dark), 1)
        self.assertIn("DARK chocolate cookies", dark[0])
        self.assertIn("not a golden chocolate-chip cookie", dark[0])
        self.assertIn("chocolate-chip", scent_props({"name": "Bodylotion Chocolate Chip Cookie"})[0])
        self.assertIn("brown cocoa dough", scent_props({"name": "Cremedusche Schoko Keks"})[0])

    def test_nothing_named_means_no_props_and_at_most_two(self):
        from babebasket.scene import MAX_SCENT_PROPS, scent_props

        self.assertEqual(scent_props({"name": "Shampoo Seidenglanz, 300 ml"}), [])
        self.assertEqual(MAX_SCENT_PROPS, 2)
        self.assertEqual(scent_props({"name": "Erdbeer Kokos Vanille Honig"}),
                         ["fresh strawberries", "coconut halves"])

    def test_no_pebbles_next_to_food(self):
        from babebasket import scene

        food = {scene.k1_props({"product_id": str(i)}, ["fresh strawberries"]) for i in range(60)}
        self.assertFalse(any("pebbles" in text for text in food))
        flowers = {scene.k1_props({"product_id": str(i)}, ["orchid flowers"]) for i in range(60)}
        self.assertTrue(any("pebbles" in text for text in flowers))
