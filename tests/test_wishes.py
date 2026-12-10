"""Owner 2026-12-10: she can ask for a product herself in the review forum (🔎 post); the bot offers up to 3."""

import json
import unittest
from unittest import mock

from babebasket import buttons, db, wishes
from tests.test_pipeline import CFG, item, safe

WISH_CFG = {**CFG, "discord": {**CFG.get("discord", {}), "wish_thread_id": "777"},
            "shortlist": {**CFG["shortlist"], "line_repeat_days": 30, "variants_max": 1}}
NOT_STOCK = {**WISH_CFG, "dm": {"stores": []}}


class FindTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        db.upsert_products(self.conn, [
            item("1", "Balea", "Handcreme Vanille & Kokos, 100 ml", "Hände", 4.7, 900, 1.45),
            item("2", "Kneipp", "Handcreme Cupuaçu & Vanille, 75 ml", "Hände", 4.6, 300, 4.35),
            item("3", "Balea", "Bodylotion Vanille, 400 ml", "Körperlotion", 4.6, 800, 1.95),
            item("4", "Isana", "Handcreme Urea, 100 ml", "Hände", 4.8, 2000, 0.99),
            item("5", "Gliss", "Haarkur Ultimate Repair, 400 ml", "Haarkur", 4.6, 1200, 3.95),
            item("6", "Balea", "Handcreme Vanille Low, 100 ml", "Hände", 3.2, 400, 1.45),
        ])

    def find(self, text, check=safe):
        return wishes.find(self.conn, NOT_STOCK, text, "2000-01-01T00:00:00+00:00", check=check)

    def test_vietnamese_words_find_the_german_names(self):
        ids = [p["product_id"] for p in self.find("kem tay vani")["options"]]
        self.assertEqual(sorted(ids), ["1", "2"])     # body lotion, plain urea cream and the 3.2★ one are out

    def test_typed_without_accents_too(self):
        self.assertEqual(self.find("kem tay vani")["options"], self.find("Kem tay mùi vani")["options"])
        self.assertTrue(self.find("mat na toc")["options"])

    def test_a_word_in_no_name_is_dropped_and_shown(self):
        out = self.find("kem tay vani nhaaa")
        self.assertEqual(sorted(p["product_id"] for p in out["options"]), ["1", "2"])
        self.assertIn("nhaaa", wishes.option_line(1, out["options"][0]))

    def test_a_brand_name_alone(self):
        self.assertEqual([p["product_id"] for p in self.find("Gliss")["options"]], ["5"])

    def test_nothing_fits_says_why(self):
        self.assertIn("none", self.find("dầu gội tóc xoăn"))
        low = wishes.find(self.conn, NOT_STOCK, "Handcreme Vanille Low", "2000", check=safe)
        self.assertIn("không đạt chuẩn", low["none"])

    def test_her_own_link_skips_the_rating_rule_but_says_so(self):
        out = self.find("https://www.dm.de/p/d/6/balea-handcreme")
        self.assertEqual(out["options"][0]["product_id"], "6")
        self.assertIn("below_rules", out["options"][0])

    def test_a_link_we_do_not_have(self):
        self.assertIn("chưa có trong kho", self.find("https://www.dm.de/p/d/999999/x")["none"])

    def test_online_only_is_never_offered(self):
        out = self.find("kem tay vani", check=lambda p: (p["product_id"] != "1", "only sold online"))
        self.assertEqual([p["product_id"] for p in out["options"]], ["2"])

    def test_already_drafted_today_points_at_it(self):
        draft_id = db.add_draft(self.conn, "dm", "5", {"product": {"store": "dm", "product_id": "5"}})
        out = self.find("gliss")
        self.assertEqual(out["already"], draft_id)

    def test_a_recent_line_is_offered_with_a_warning(self):
        db.add_draft(self.conn, "dm", "9", {"product": {"store": "dm", "product_id": "9", "brand": "Gliss",
                                                        "name": "Haarkur Million Gloss, 400 ml"}})
        out = wishes.find(self.conn, NOT_STOCK, "gliss", "2999-01-01", check=safe)  # not today: a line repeat
        self.assertIn("30 ngày", out["options"][0]["line_note"])


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        db.upsert_products(self.conn, [item("1", "Balea", "Handcreme Vanille, 100 ml", "Hände", 4.7, 900, 1.45)])
        self.sent = []

    def send(self, channel, card):
        self.sent.append((channel, card))
        return {"id": "m1"}

    def tap(self, custom_id, kind=3, text=None, owner="42"):
        data = {"custom_id": custom_id}
        if text is not None:
            data["components"] = [{"type": 1, "components": [{"custom_id": "text", "value": text}]}]
        return buttons.handle(self.conn, {"type": kind, "data": data, "user_id": owner, "message_id": "m1"}, ["42"])

    def test_ask_offer_choose_draft(self):
        self.assertEqual(self.tap("bb|ask|0|open|")["type"], 9)        # the pop-up opens
        self.tap("bb|ask|0|wish|", kind=5, text="kem tay vani")
        with mock.patch.object(wishes.catalog, "make_safety_checker", return_value=safe):
            self.assertEqual(wishes.offer(self.conn, NOT_STOCK, "2000", send=self.send), 1)
        channel, card = self.sent[0]
        self.assertEqual(channel, "777")
        self.assertIn("Handcreme Vanille", card["content"])
        ids = [b["custom_id"] for b in card["components"][0]["components"]]
        self.assertEqual(ids, ["bb|ask|1|pick|1", "bb|ask|1|pick|0"])

        answer = self.tap("bb|ask|1|pick|1")
        self.assertEqual(answer["type"], 7)
        self.assertTrue(all(b["disabled"] for b in answer["data"]["components"][0]["components"]))
        for again in ("bb|ask|1|pick|1", "bb|ask|1|pick|0"):  # a second tap or a late "none" only redraws
            redraw = self.tap(again)["data"]["components"][0]["components"]
            self.assertEqual(redraw[0]["style"], buttons.GREEN)
        self.assertEqual(wishes.get(self.conn, 1)["status"], "chosen")

        made = wishes.make_chosen(self.conn, NOT_STOCK, lambda p, cfg: {"product": p, "draft": {}})
        self.assertEqual(len(made), 1)
        row = self.conn.execute("SELECT status, payload FROM drafts WHERE id = ?", (made[0],)).fetchone()
        self.assertEqual(row["status"], "drafted")
        self.assertEqual(json.loads(row["payload"])["wish"]["text"], "kem tay vani")
        self.assertEqual(wishes.get(self.conn, 1)["status"], "done")

    def test_none_of_them(self):
        self.tap("bb|ask|0|wish|", kind=5, text="kem tay vani")
        with mock.patch.object(wishes.catalog, "make_safety_checker", return_value=safe):
            wishes.offer(self.conn, NOT_STOCK, "2000", send=self.send)
        self.tap("bb|ask|1|pick|0")
        self.assertEqual(wishes.get(self.conn, 1)["status"], "done")
        self.assertEqual(wishes.make_chosen(self.conn, NOT_STOCK, lambda p, cfg: {}), [])

    def test_only_the_owner(self):
        self.assertIn("Chỉ chủ shop", self.tap("bb|ask|0|open|", owner="1")["data"]["content"])

    def test_a_failed_draft_is_reported_not_retried_forever(self):
        self.tap("bb|ask|0|wish|", kind=5, text="kem tay vani")
        with mock.patch.object(wishes.catalog, "make_safety_checker", return_value=safe):
            wishes.offer(self.conn, NOT_STOCK, "2000", send=self.send)
        self.tap("bb|ask|1|pick|1")

        def boom(p, cfg):
            raise RuntimeError("llm down")
        self.assertEqual(wishes.make_chosen(self.conn, NOT_STOCK, boom), [])
        self.assertEqual(wishes.get(self.conn, 1)["status"], "failed")

    def test_no_wish_post_configured_does_nothing(self):
        self.tap("bb|ask|0|wish|", kind=5, text="kem tay vani")
        self.assertEqual(wishes.offer(self.conn, CFG, "2000", send=self.send), 0)
        self.assertEqual(self.sent, [])


class NeonAuditTest(unittest.TestCase):
    """Neon audit 2026-12-10."""

    def setUp(self):
        self.conn = db.connect(":memory:")
        self.sent = []

    def send(self, channel, card):
        self.sent.append(card["content"])
        return {"id": "m9"}

    def test_a_shampoo_and_its_conditioner_are_one_option(self):
        db.upsert_products(self.conn, [
            item("1", "Gliss", "Shampoo Ultimate Repair, 250 ml", "Shampoo", 4.7, 900, 3.95),
            item("2", "Gliss", "Spülung Ultimate Repair, 200 ml", "Spülung", 4.7, 800, 3.95),
        ])
        out = wishes.find(self.conn, NOT_STOCK, "gliss", "2000", check=safe)
        self.assertEqual(len(out["options"]), 1)
        self.assertEqual(out["options"][0]["pair"]["product_id"], "2")

    def test_a_link_without_a_price(self):
        db.upsert_products(self.conn, [item("6", "Balea", "Handcreme X, 100 ml", "Hände", 4.7, 900, None)])
        out = wishes.find(self.conn, NOT_STOCK, "https://www.dm.de/p/d/6/x", "2000", check=safe)
        self.assertIn("chưa có giá", out["none"])

    def test_one_drafted_product_does_not_hide_the_others(self):
        db.upsert_products(self.conn, [item("1", "Balea", "Handcreme A, 100 ml", "Hände", 4.7, 900, 1.45),
                                       item("2", "Balea", "Handcreme B, 100 ml", "Hände", 4.6, 900, 1.45)])
        db.add_draft(self.conn, "dm", "1", {"product": {"store": "dm", "product_id": "1"}})
        out = wishes.find(self.conn, NOT_STOCK, "kem tay balea", "2000", check=safe)
        self.assertEqual([p["product_id"] for p in out["options"]], ["2"])

    def test_a_short_word_does_not_match_inside_another(self):
        db.upsert_products(self.conn, [item("1", "Balea", "Handcreme Vitamin, 100 ml", "Hände", 4.7, 900, 1.45),
                                       item("2", "NIVEA", "Handcreme Intensive, 100 ml", "Hände", 4.7, 900, 2.45)])
        out = wishes.find(self.conn, NOT_STOCK, "kem tay mịn Nivea", "2000", check=safe)
        self.assertEqual([p["product_id"] for p in out["options"]], ["2"])

    def test_word_table_cases(self):
        def de(text):
            return " ".join(p.pattern for p in wishes.terms(text)[0])
        self.assertIn("körperbutter", de("bơ dưỡng thể"))
        self.assertIn("erdbeer", de("strawberry shower gel"))
        self.assertIn("grüntee", de("trà xanh"))
        self.assertIn("nagel", de("kem dưỡng tay"))
        rose = wishes.terms("hoa hồng")[0][0]
        self.assertFalse(rose.search("Hydroserum"))
        self.assertTrue(rose.search("Duschgel Rose"))

    def test_a_run_that_died_does_not_leave_wishes_stuck(self):
        import datetime as dt

        a, b = wishes.record(self.conn, "x"), wishes.record(self.conn, "y")
        old = "2000-01-01T00:00:00+00:00"
        self.conn.execute("UPDATE wishes SET status = 'offering', claimed_at = ? WHERE id = ?", (old, a))
        self.conn.execute("UPDATE wishes SET status = 'drafting', claimed_at = ? WHERE id = ?", (old, b))
        self.assertEqual(wishes.recover_stale(self.conn, dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)), [b])
        self.assertEqual(wishes.get(self.conn, a)["status"], "new")
        self.assertEqual(wishes.get(self.conn, b)["status"], "failed")

    def test_a_failed_draft_is_told_in_the_wish_post(self):
        wish = wishes.record(self.conn, "kem tay")
        self.conn.execute("UPDATE wishes SET status = 'chosen', chosen = 1, options = ? WHERE id = ?",
                          (json.dumps([{"store": "dm", "product_id": "1"}]), wish))

        def boom(p, cfg):
            raise RuntimeError("llm down")
        wishes.make_chosen(self.conn, WISH_CFG, boom, send=self.send)
        self.assertIn("Không làm được bài", self.sent[0])

    def test_buttons_are_saved_before_they_show(self):
        db.upsert_products(self.conn, [item("1", "Balea", "Handcreme A, 100 ml", "Hände", 4.7, 900, 1.45)])
        wishes.record(self.conn, "kem tay")
        seen = []

        def send(channel, card):
            seen.append(wishes.get(self.conn, 1)["status"])
            return {"id": "m1"}
        with mock.patch.object(wishes.catalog, "make_safety_checker", return_value=safe):
            wishes.offer(self.conn, NOT_STOCK, "2000", send=send)
        self.assertEqual(seen, ["offered"])

    def test_a_tap_again_after_a_lost_answer_shows_the_choice(self):
        wish = wishes.record(self.conn, "kem tay")
        self.conn.execute("UPDATE wishes SET status = 'chosen', chosen = 2, options = ? WHERE id = ?",
                          (json.dumps([{}, {}]), wish))
        answer = buttons.handle(self.conn, {"type": 3, "data": {"custom_id": f"bb|ask|{wish}|pick|2"},
                                            "user_id": "42", "message_id": "m1"}, ["42"])
        self.assertEqual(answer["type"], 7)
        styles = [b["style"] for b in answer["data"]["components"][0]["components"]]
        self.assertEqual(styles[1], buttons.GREEN)


class LiveSearchTest(unittest.TestCase):
    """Owner 2026-12-10: a product the catalogue does not have is searched on dm.de itself."""

    def setUp(self):
        self.conn = db.connect(":memory:")
        self.asked = []

    def live_rows(self):
        return [item("77", "Weleda", "Handcreme Granatapfel, 50 ml", "Hände", 4.7, 400, 6.95),
                item("78", "Rossmann", "Nur ein Duschgel, 300 ml", "Dusche", 4.7, 400, 1.0)]

    def live(self, query):
        self.asked.append(query)
        return self.live_rows()

    def find(self, text, live=None, check=safe):
        return wishes.find(self.conn, NOT_STOCK, text, "2000", check=check, live=live or self.live)

    def test_a_product_the_catalogue_lacks_is_found_on_dm_and_kept(self):
        out = self.find("kem tay lựu")
        self.assertEqual(self.asked, ["Handcreme Granatapfel"])
        self.assertEqual([p["product_id"] for p in out["options"]], ["77"])
        self.assertTrue(out["live"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM products WHERE product_id = '77'").fetchone()[0], 1)

    def test_the_catalogue_answers_first_and_dm_is_not_asked(self):
        db.upsert_products(self.conn, [item("1", "Balea", "Handcreme Vanille, 100 ml", "Hände", 4.7, 900, 1.45)])
        out = self.find("kem tay vani")
        self.assertEqual(self.asked, [])
        self.assertEqual(out["options"][0]["product_id"], "1")

    def test_dm_finds_nothing_says_so(self):
        out = self.find("kem tay lựu", live=lambda q: [])
        self.assertIn("tìm trực tiếp trên dm.de", out["none"])

    def test_dm_busy_is_told_not_a_crash(self):
        def busy(q):
            raise RuntimeError("HTTP 429 for GET x")
        self.assertIn("giới hạn tạm thời", self.find("kem tay lựu", live=busy)["none"])

    def test_a_dm_link_we_never_scraped_is_looked_up_by_its_number(self):
        asked = []

        def live(q):
            asked.append(q)
            return [item("55", "Balea", "Handcreme Neu, 100 ml", "Hände", 4.7, 300, 1.45)]
        out = self.find("https://www.dm.de/p/d/55/balea-handcreme-neu", live=live)
        self.assertEqual(asked, ["55"])
        self.assertEqual(out["options"][0]["product_id"], "55")

    def test_a_rossmann_link_is_not_searched(self):
        out = self.find("https://www.rossmann.de/de/pflege-x/p/4068134235749")
        self.assertEqual(self.asked, [])
        self.assertIn("Rossmann không cho tìm tự động", out["none"])

    def test_an_unscraped_brand_in_a_known_type_asks_dm(self):
        db.upsert_products(self.conn, [item("1", "Balea", "Handcreme Vanille, 100 ml", "Hände", 4.7, 900, 1.45)])
        asked = []

        def live(q):
            asked.append(q)
            return [item("90", "Neutrogena", "Handcreme Norwegische Formel, 75 ml", "Hände", 4.8, 700, 3.2)]
        out = self.find("kem tay Neutrogena", live=live)
        self.assertEqual(len(asked), 1)
        self.assertEqual(out["options"][0]["product_id"], "90")

    def test_unrelated_rows_from_a_wide_dm_search_are_not_kept(self):
        rows = [item("77", "Weleda", "Handcreme Granatapfel, 50 ml", "Hände", 4.7, 400, 6.95),
                item("79", "Catrice", "Mascara Lash Princess", "Augen Make-up", 4.7, 900, 5.0)]
        self.find("kem tay lựu", live=lambda q: rows)
        ids = {r[0] for r in self.conn.execute("SELECT product_id FROM products")}
        self.assertEqual(ids, {"77"})

    def test_when_dm_fails_the_catalogue_near_matches_still_answer(self):
        db.upsert_products(self.conn, [item("1", "Balea", "Handcreme Vanille, 100 ml", "Hände", 4.7, 900, 1.45)])

        def busy(q):
            raise RuntimeError("HTTP 429 for GET x")
        out = self.find("kem tay Neutrogena", live=busy)
        self.assertEqual(out["options"][0]["product_id"], "1")

    def test_a_dm_barcode_link_we_never_scraped_is_looked_up_by_barcode(self):
        row = item("56", "Balea", "Handcreme Neu, 100 ml", "Hände", 4.7, 300, 1.45)
        row["gtin"] = "4066447123456"
        asked = []

        def live(q):
            asked.append(q)
            return [row]
        out = self.find("https://www.dm.de/balea-handcreme-p4066447123456.html", live=live)
        self.assertEqual(asked, ["4066447123456"])
        self.assertEqual(out["options"][0]["product_id"], "56")

    def test_found_but_not_good_enough_is_still_refused(self):
        out = self.find("kem tay lựu", live=lambda q: [item("77", "Weleda", "Handcreme Granatapfel, 50 ml", "Hände", 3.1, 400, 6.95)])
        self.assertIn("none", out)


class RefillWithWishesTest(unittest.TestCase):
    def test_wish_drafts_do_not_count_for_the_daily_list(self):
        from babebasket import cli

        conn = db.connect(":memory:")
        draft = db.add_draft(conn, "dm", "1", {"product": {"store": "dm", "product_id": "1"}, "wish": {"id": 1}})
        db.set_status(conn, draft, "rejected")
        cfg = {**CFG, "shortlist": {**CFG["shortlist"], "per_day": 3}}
        with mock.patch.object(cli, "daily_running", return_value=False), \
                mock.patch.object(cli.shortlist, "pick") as pick:
            self.assertEqual(cli.cmd_refill(cfg, conn), [])   # a ❌ on a wish is not a daily slot to refill
        pick.assert_not_called()


class TermsTest(unittest.TestCase):
    def test_accents_keep_words_apart(self):
        """Hydrogen audit 2026-12-10: "dầu" (oil) is not "dâu" (strawberry), "cảm" not "cam", "nám" not "nam"."""
        for text, wrong in [("dầu dừa", "erdbeer"), ("da nhạy cảm", "orange"), ("kem trị nám", "männer")]:
            patterns, _ = wishes.terms(text)
            self.assertFalse(any(wrong in p.pattern for p in patterns), text)
        self.assertTrue(any("erdbeer" in p.pattern for p in wishes.terms("sữa tắm dâu")[0]))

    def test_rating_missing_does_not_crash(self):
        p = {"brand": "X", "name": "Y", "rating": None, "review_count": 3, "price_eur": 1, "store": "dm"}
        self.assertIn("chưa có đánh giá", wishes.option_line(1, p))

    def test_words(self):
        patterns, words = wishes.terms("Tôi muốn dầu gội cho tóc xoăn của Gliss")
        self.assertEqual(words, ["gliss"])
        self.assertEqual(len(patterns), 2)

    def test_matching_ignores_accents_and_apostrophes(self):
        p = {"brand": "L'ORÉAL PARiS", "name": "Fußcreme"}
        self.assertTrue(wishes.matches(p, [], ["loreal"]))
        self.assertTrue(wishes.matches(p, [], ["fusscreme"]))


if __name__ == "__main__":
    unittest.main()
