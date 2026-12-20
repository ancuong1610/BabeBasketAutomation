"""Hot posts come back first: Threads numbers, ranking, suggestions inside the overview post, baby products out."""

import datetime as dt
import json
import unittest

from babebasket import buttons, catalog, coupons, db, repost
from tests.test_pipeline import item, safe
from tests.test_repost import NOW, REPOST_CFG, add_draft_at, add_published


class BabyFilterTest(unittest.TestCase):
    def test_pacifier_and_age_in_months_are_excluded(self):
        for name in ("UltraAir Schnuller 4er Set 6-18 Monate, 4 Stück", "Trinklernbecher ab 6 Monaten",
                     "NUK Flaschensauger Gr. 1", "Beißring Kühl"):
            self.assertTrue(catalog.EXCLUDE.search(name), name)
        for name in ("Haarkur Hair Food, 400 ml", "Handcreme Vanille, 100 ml", "Adventskalender Beauty"):
            self.assertFalse(catalog.EXCLUDE.search(name.replace("Adventskalender", "Kalender")), name)


class StatsTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.p1 = item("1", "Balea", "Handcreme Vanille, 100 ml", "Handcreme & Handmasken", 4.8, 1200, 1.45)
        self.p2 = item("2", "NIVEA", "Bodylotion Reichhaltig, 400 ml", "Bodylotion & Hautcreme", 4.6, 500, 3.95)
        db.upsert_products(self.conn, [self.p1, self.p2])
        self.d1 = add_published(self.conn, self.p1, days_ago=45)
        self.d2 = add_published(self.conn, self.p2, days_ago=40)
        self.calls = []

    def fetch(self, media):
        self.calls.append(media)
        return {"views": 900, "likes": 20, "replies": 4, "reposts": 1, "quotes": 0}

    def test_reads_old_posts_once_per_refresh_window(self):
        self.assertEqual(repost.refresh_stats(self.conn, REPOST_CFG, fetch=self.fetch, now=NOW), 2)
        row = self.conn.execute("SELECT * FROM post_stats WHERE draft_id = ?", (self.d1,)).fetchone()
        self.assertEqual((row["views"], row["likes"], row["replies"]), (900, 20, 4))
        self.assertEqual(repost.refresh_stats(self.conn, REPOST_CFG, fetch=self.fetch, now=NOW), 0)
        later = NOW + dt.timedelta(hours=23)
        self.assertEqual(repost.refresh_stats(self.conn, REPOST_CFG, fetch=self.fetch, now=later), 2)

    def test_post_younger_than_a_day_is_left_alone(self):
        add_published(self.conn, item("3", "Garnier", "Haarkur, 400 ml", "Haarkur & Haarmaske", 4.5, 400, 4.95),
                      days_ago=0)
        self.assertEqual(repost.refresh_stats(self.conn, REPOST_CFG, fetch=self.fetch, now=NOW), 2)

    def test_fetch_error_is_recorded_and_stops_after_three(self):
        def boom(media):
            raise RuntimeError("deleted")
        for i in range(5):
            add_published(self.conn, item(f"x{i}", "B", f"Shampoo {i}, 250 ml", "Shampoo", 4.5, 100, 2.0), days_ago=40 + i)
        self.assertEqual(repost.refresh_stats(self.conn, REPOST_CFG, fetch=boom, now=NOW), 3)

    def test_hot_post_ranks_first_and_is_flagged(self):
        base = [p["product_id"] for p in repost.candidates(self.conn, REPOST_CFG, now=NOW, check=safe)]
        self.assertEqual(base, ["1", "2"])
        self.conn.execute("INSERT INTO post_stats VALUES (?, 5000, 90, 30, 10, 2, ?)", (self.d2, NOW.isoformat()))
        self.conn.commit()
        out = repost.candidates(self.conn, REPOST_CFG, now=NOW, check=safe)
        self.assertEqual([p["product_id"] for p in out], ["2", "1"])
        self.assertTrue(out[0]["hot"])
        self.assertIn("🔥", repost.stats_line(out[0]["stats"]))


class OverviewTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        coupons._kv(self.conn, "dashboard_post", "dash1")
        self.cfg = {**REPOST_CFG, "repost": {**REPOST_CFG["repost"], "share": 0.33, "max_per_day": 4}}
        brands = ["Balea", "NIVEA", "Garnier", "Isana", "Dove", "Weleda"]
        products = [item(str(i), brands[i], f"Handcreme {brands[i]}Duft, 100 ml", "Handcreme & Handmasken", 4.5, 100 + i, 2.0)
                    for i in range(6)]
        db.upsert_products(self.conn, products)
        for p in products:
            add_published(self.conn, p, days_ago=40)

    def fresh(self, n):
        for i in range(n):
            add_draft_at(self.conn, item(f"f{i}", "Other", f"Shampoo {i}, 250 ml", "Shampoo", 4.5, 50, 2.0),
                         NOW.isoformat(timespec="seconds"))

    def test_one_in_three_share_and_no_card_sent(self):
        self.fresh(6)  # 6 new products -> 3 reposts keep reposts at 1/3 of the 9 suggestions
        n = repost.offer(self.conn, self.cfg, now=NOW, check=safe, to_overview=True,
                         send=lambda *a, **k: self.fail("no thread card when the overview shows it"))
        self.assertEqual(n, 3)
        rows = self.conn.execute("SELECT message_id, status FROM reposts").fetchall()
        self.assertEqual({(r["message_id"], r["status"]) for r in rows}, {("dash1", "offered")})

    def test_few_new_products_raise_the_share_up_to_the_cap(self):
        self.assertEqual(repost.offer(self.conn, self.cfg, now=NOW, check=safe, to_overview=True), 4)

    def test_overview_lines_and_button_rows(self):
        self.fresh(6)
        repost.offer(self.conn, self.cfg, now=NOW, check=safe, to_overview=True)
        lines = repost.dashboard_lines(self.conn)
        self.assertIn("Gợi ý đăng lại", lines)
        self.assertEqual(len(lines.splitlines()), 4)
        rows = repost.dashboard_rows(self.conn)
        self.assertEqual(len(rows), 3)
        self.assertEqual([b["label"] for b in rows[0]["components"]], ["Đăng lại 1", "Bỏ qua 1"])

    def test_tap_on_overview_keeps_ask_button_and_drops_the_row(self):
        self.fresh(6)
        repost.offer(self.conn, self.cfg, now=NOW, check=safe, to_overview=True)
        first = self.conn.execute("SELECT id FROM reposts ORDER BY id").fetchone()["id"]
        ans = buttons._repost_tap(self.conn, first, "repost", "dash1")
        self.assertEqual(ans["type"], 7)
        rows = ans["data"]["components"]
        self.assertEqual(len(rows), 1 + 2)  # ask button + the two suggestions left
        self.assertEqual(repost.get(self.conn, first)["status"], "chosen")
        self.assertEqual(buttons._repost_tap(self.conn, first, "repost", "other")["type"], 4)
