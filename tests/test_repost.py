"""Repost pool ("đăng lại bài cũ"): candidates, daily idempotent suggestions, button taps and draft creation."""

import datetime as dt
import json
import unittest
from unittest import mock

from babebasket import buttons, cli, coupons, db, discord, repost, shortlist
from tests.test_pipeline import CFG, item, safe

NOW = dt.datetime(2026, 12, 16, 10, 0, tzinfo=dt.timezone.utc)

REPOST_CFG = {
    **CFG,
    "discord": {**CFG.get("discord", {}), "forum_channel_id": "900", "channel_id": "800", "buttons": True},
    "shortlist": {**CFG["shortlist"], "line_repeat_days": 30},
    "dm": {"stores": []},
    "repost": {"enabled": True, "per_day": 3, "min_days": 30, "cooldown_days": 90},
}


def add_published(conn, product: dict, days_ago: int, *, now: dt.datetime = NOW,
                  repost_of: int | None = None) -> int:
    pub_at = (now - dt.timedelta(days=days_ago)).isoformat(timespec="seconds")
    payload = {
        "product": product,
        "draft": {"captions": [{"style": "short", "text": "hello"}]},
        "posted": {"threads": {"id": "t1", "permalink": "https://t/1", "published_at": pub_at}},
    }
    if repost_of is not None:
        payload["repost_of"] = repost_of
    cur = conn.execute(
        "INSERT INTO drafts (store, product_id, created_at, payload, status, decided_at) "
        "VALUES (?, ?, ?, ?, 'published', ?)",
        (product["store"], str(product["product_id"]), pub_at, json.dumps(payload, ensure_ascii=False), pub_at),
    )
    conn.commit()
    return cur.lastrowid


def add_draft_at(conn, product: dict, created_at: str, status: str = "pending", **extra_payload) -> int:
    payload = {"product": product, "draft": {}, **extra_payload}
    cur = conn.execute(
        "INSERT INTO drafts (store, product_id, created_at, payload, status) VALUES (?, ?, ?, ?, ?)",
        (product["store"], str(product["product_id"]), created_at, json.dumps(payload, ensure_ascii=False), status),
    )
    conn.commit()
    return cur.lastrowid


class CandidatesTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.p1 = item("1", "Balea", "Handcreme Vanille, 100 ml", "Handcreme & Handmasken", 4.8, 1200, 1.45)
        self.p2 = item("2", "NIVEA", "Bodylotion Reichhaltig, 400 ml", "Bodylotion & Hautcreme", 4.6, 500, 3.95)
        self.p3 = item("3", "Garnier", "Haarkur Hair Food, 400 ml", "Haarkur & Haarmaske", 4.5, 400, 4.95)
        db.upsert_products(self.conn, [self.p1, self.p2, self.p3])

    def test_age_filter_and_ranking(self):
        d1 = add_published(self.conn, self.p1, days_ago=45)
        d2 = add_published(self.conn, self.p2, days_ago=31)
        add_published(self.conn, self.p3, days_ago=15)  # too recent (< 30 days)

        out = repost.candidates(self.conn, REPOST_CFG, now=NOW, check=safe)
        self.assertEqual([p["product_id"] for p in out], ["1", "2"])  # ranked by shortlist score
        self.assertEqual(out[0]["repost_of"], d1)
        self.assertEqual(out[1]["repost_of"], d2)

    def test_uses_latest_published_draft_for_age(self):
        add_published(self.conn, self.p1, days_ago=100)
        add_published(self.conn, self.p1, days_ago=10)  # published again recently
        out = repost.candidates(self.conn, REPOST_CFG, now=NOW, check=safe)
        self.assertEqual(out, [])

    def test_cooldown_blocks_recent_repost_and_suggestion(self):
        d1 = add_published(self.conn, self.p1, days_ago=120)
        add_published(self.conn, self.p1, days_ago=40, repost_of=d1)  # reposted 40d ago (< 90d cooldown)
        add_published(self.conn, self.p2, days_ago=60)
        # p2 was suggested 20 days ago -> in cooldown
        repost.setup(self.conn)
        self.conn.execute(
            "INSERT INTO reposts (created_at, store, product_id, source_draft_id, last_published_at, product, status) "
            "VALUES (?, 'dm', '2', 2, ?, ?, 'offered')",
            ((NOW - dt.timedelta(days=20)).isoformat(timespec="seconds"),
             (NOW - dt.timedelta(days=60)).isoformat(timespec="seconds"),
             json.dumps(self.p2)),
        )
        self.conn.commit()
        out = repost.candidates(self.conn, REPOST_CFG, now=NOW, check=safe)
        self.assertEqual(out, [])

        # 55 days later: p1's repost is 95d old (eligible), p2's suggestion is 75d old (still in cooldown)
        mid = NOW + dt.timedelta(days=55)
        self.assertEqual([p["product_id"] for p in repost.candidates(self.conn, REPOST_CFG, now=mid, check=safe)], ["1"])

        # 75 days later: both p1 (115d) and p2 (95d) are past the 90-day cooldown
        later = NOW + dt.timedelta(days=75)
        out_later = repost.candidates(self.conn, REPOST_CFG, now=later, check=safe)
        self.assertEqual([p["product_id"] for p in out_later], ["1", "2"])

    def test_ineligible_products_and_store_stock_and_rejected(self):
        low_rating = item("10", "Balea", "Shampoo Low, 300 ml", "Shampoo", 3.5, 500, 1.45)
        lip_item = item("11", "Balea", "Lippenbalsam Rose, 4.8 g", "Gesichtspflege", 4.8, 900, 0.95)
        rejected_item = item("12", "Dove", "Duschgel Seidig, 250 ml", "Duschgel", 4.7, 600, 2.25)
        oos_item = item("13", "Gliss", "Haaröl Elixir, 75 ml", "Haaröl", 4.7, 600, 5.95)
        delisted = item("14", "Isana", "Bodylotion Soft, 400 ml", "Bodylotion & Hautcreme", 4.6, 500, 1.95)
        db.upsert_products(self.conn, [low_rating, lip_item, rejected_item, oos_item])  # delisted not in products

        for p in (self.p1, low_rating, lip_item, rejected_item, oos_item, delisted):
            add_published(self.conn, p, days_ago=50)
        add_draft_at(self.conn, rejected_item, (NOW - dt.timedelta(days=5)).isoformat(timespec="seconds"), status="rejected")

        cfg_with_stores = {**REPOST_CFG, "dm": {"stores": ["D13J"]}}
        with mock.patch("babebasket.stores.dm.in_store", side_effect=lambda dan, stores: (dan != "13", "out of stock")):
            out = repost.candidates(self.conn, cfg_with_stores, now=NOW, check=safe)
        self.assertEqual([p["product_id"] for p in out], ["1"])

    def test_line_repeat_rule(self):
        same_line_old = item("20", "Balea", "Handcreme Olive, 100 ml", "Handcreme & Handmasken", 4.6, 400, 1.45)
        same_line_recent = item("21", "Balea", "Handcreme Kamille, 100 ml", "Handcreme & Handmasken", 4.7, 500, 1.45)
        db.upsert_products(self.conn, [same_line_old, same_line_recent])
        add_published(self.conn, self.p1, days_ago=60)
        add_published(self.conn, same_line_old, days_ago=60)
        add_published(self.conn, self.p2, days_ago=60)

        # Within the same candidate batch, only the higher-scored Balea hand cream is picked
        out = repost.candidates(self.conn, REPOST_CFG, now=NOW, check=safe)
        self.assertEqual([p["product_id"] for p in out], ["1", "2"])

        # If another Balea hand cream was drafted 10 days ago, Balea hand creams are blocked
        add_draft_at(self.conn, same_line_recent, (NOW - dt.timedelta(days=10)).isoformat(timespec="seconds"), status="published")
        out2 = repost.candidates(self.conn, REPOST_CFG, now=NOW, check=safe)
        self.assertEqual([p["product_id"] for p in out2], ["2"])

    def test_candidates_limit_stops_safety_checks_early(self):
        for p in (self.p1, self.p2, self.p3):
            add_published(self.conn, p, days_ago=45)
        checked = []

        def counting_check(p):
            checked.append(p["product_id"])
            return True, ""

        out = repost.candidates(self.conn, REPOST_CFG, now=NOW, check=counting_check, limit=1)
        self.assertEqual([p["product_id"] for p in out], ["1"])
        self.assertEqual(checked, ["1"])


class OfferAndFlowTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.products = [
            item("1", "Balea", "Handcreme Vanille, 100 ml", "Handcreme & Handmasken", 4.9, 1500, 1.45),
            item("2", "NIVEA", "Bodylotion Soft, 400 ml", "Bodylotion & Hautcreme", 4.8, 1200, 3.95),
            item("3", "Garnier", "Haarkur Banana, 400 ml", "Haarkur & Haarmaske", 4.7, 900, 4.95),
            item("4", "Dove", "Duschgel Shea, 250 ml", "Duschgel", 4.6, 800, 2.45),
            item("5", "Kneipp", "Badesalz Lavendel, 600 g", "Badezusatz & Badesalz", 4.6, 700, 3.95),
            item("6", "Gliss", "Haaröl Repair, 75 ml", "Haaröl", 4.5, 600, 5.95),
        ]
        db.upsert_products(self.conn, self.products)
        for p in self.products:
            add_published(self.conn, p, days_ago=45)
        self.sent = []
        self.posts = []

    def send(self, channel, card):
        mid = f"m{len(self.sent) + 1}"
        self.sent.append((channel, card))
        return {"id": mid}

    def create_post(self, forum, name, card):
        self.posts.append((forum, name, card))
        return "thread-repost"

    def tap(self, custom_id, owner="42", message_id="m1"):
        return buttons.handle(
            self.conn,
            {"type": 3, "data": {"custom_id": custom_id}, "user_id": owner, "message_id": message_id},
            ["42"],
        )

    def test_once_per_berlin_day_idempotent_and_card_content(self):
        # 3 fresh drafts today -> normal per_day = 3
        today_ts = NOW.isoformat(timespec="seconds")
        for i in range(3):
            add_draft_at(self.conn, item(f"f{i}", "Brand", f"Fresh {i}, 100 ml", "Shampoo", 4.5, 50, 2.0), today_ts)

        n1 = repost.offer(self.conn, REPOST_CFG, now=NOW, send=self.send, create_post=self.create_post, check=safe)
        self.assertEqual(n1, 3)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0][0], "900")
        self.assertEqual(len(self.sent), 3)

        channel, card = self.sent[0]
        self.assertEqual(channel, "thread-repost")
        self.assertIn("Balea Handcreme Vanille, 100 ml", card["content"])
        self.assertIn("€1.45", card["content"])
        self.assertIn("4.9★ (1500)", card["content"])
        self.assertIn("01/11", card["content"])  # 45 days before 2026-12-16
        btns = card["components"][0]["components"]
        self.assertEqual([b["label"] for b in btns], ["Đăng lại", "Bỏ qua"])
        self.assertEqual([b["custom_id"] for b in btns], ["bb|rep|1|repost|", "bb|rep|1|skip|"])

        # Second call on the same Berlin day does nothing
        n2 = repost.offer(self.conn, REPOST_CFG, now=NOW + dt.timedelta(hours=3), send=self.send,
                          create_post=self.create_post, check=safe)
        self.assertEqual(n2, 0)
        self.assertEqual(len(self.sent), 3)

        # Next Berlin day offers the remaining 3 products (reusing the same forum thread)
        n3 = repost.offer(self.conn, REPOST_CFG, now=NOW + dt.timedelta(days=1), send=self.send,
                          create_post=self.create_post, check=safe)
        self.assertEqual(n3, 3)
        self.assertEqual(len(self.posts), 1)

    def test_shortfall_raises_per_day_capped_at_5(self):
        # 0 fresh drafts today (1 wish draft should not count as fresh) -> shortfall 3 -> min(5, 3+3) = 5
        today_ts = NOW.isoformat(timespec="seconds")
        add_draft_at(self.conn, item("w1", "Brand", "Wish, 100 ml", "Shampoo", 4.5, 50, 2.0),
                     today_ts, wish={"id": 1, "text": "x"})
        n = repost.offer(self.conn, REPOST_CFG, now=NOW, send=self.send, create_post=self.create_post, check=safe)
        self.assertEqual(n, 5)

    def test_shortfall_of_1_raises_per_day_to_4(self):
        today_ts = NOW.isoformat(timespec="seconds")
        for i in range(2):
            add_draft_at(self.conn, item(f"f{i}", "Brand", f"Fresh {i}, 100 ml", "Shampoo", 4.5, 50, 2.0), today_ts)
        n = repost.offer(self.conn, REPOST_CFG, now=NOW, send=self.send, create_post=self.create_post, check=safe)
        self.assertEqual(n, 4)

    def test_disabled_config_offers_nothing(self):
        cfg = {**REPOST_CFG, "repost": {**REPOST_CFG["repost"], "enabled": False}}
        self.assertEqual(repost.offer(self.conn, cfg, now=NOW, send=self.send, check=safe), 0)
        self.assertEqual(self.sent, [])

    def test_tap_repost_creates_one_draft_with_card_note_and_blocks_double_tap(self):
        repost.offer(self.conn, REPOST_CFG, now=NOW, send=self.send, create_post=self.create_post, check=safe)

        # Non-owner cannot tap
        denied = self.tap("bb|rep|1|repost|", owner="999", message_id="m1")
        self.assertEqual(denied["type"], 4)
        self.assertEqual(repost.get(self.conn, 1)["status"], "offered")

        # Stale / mismatched message_id is rejected
        wrong_msg = self.tap("bb|rep|1|repost|", owner="42", message_id="m999")
        self.assertEqual(wrong_msg["type"], 4)
        self.assertEqual(repost.get(self.conn, 1)["status"], "offered")

        # First tap marks chosen and disables buttons
        ans1 = self.tap("bb|rep|1|repost|", message_id="m1")
        self.assertEqual(ans1["type"], 7)
        self.assertTrue(all(b["disabled"] for b in ans1["data"]["components"][0]["components"]))
        self.assertEqual(repost.get(self.conn, 1)["status"], "chosen")

        # Second tap (double tap) is idempotent
        ans2 = self.tap("bb|rep|1|repost|", message_id="m1")
        self.assertEqual(ans2["type"], 7)

        # make_chosen creates exactly one new draft with repost_of and card note
        def fake_make_draft(product, cfg):
            return {
                "product": product,
                "quote": {"shelf_eur": product["price_eur"], "coupon_pct": 0, "cost_eur": product["price_eur"]},
                "draft": {"captions": [{"style": "short", "text": "Fresh caption"}]},
                "warnings": [],
            }

        made = repost.make_chosen(self.conn, REPOST_CFG, fake_make_draft)
        self.assertEqual(len(made), 1)
        # Running make_chosen again does not create another draft
        self.assertEqual(repost.make_chosen(self.conn, REPOST_CFG, fake_make_draft), [])

        row = self.conn.execute("SELECT status, payload FROM drafts WHERE id = ?", (made[0],)).fetchone()
        self.assertEqual(row["status"], "drafted")
        payload = json.loads(row["payload"])
        self.assertEqual(payload["repost_of"], 1)
        note = repost.card_note(payload)
        self.assertEqual(note, "Đăng lại bài #1 (đăng lần cuối 01/11)")

        card = discord.build_card(made[0], payload["product"], payload["quote"], payload["draft"],
                                  payload["warnings"], buttons=True, repost_note=note)
        self.assertIn("Đăng lại bài #1 (đăng lần cuối 01/11)", card["content"])

    def test_tap_skip_records_cooldown(self):
        repost.offer(self.conn, REPOST_CFG, now=NOW, send=self.send, create_post=self.create_post, check=safe)
        ans = self.tap("bb|rep|2|skip|", message_id="m2")
        self.assertEqual(ans["type"], 7)
        self.assertEqual(repost.get(self.conn, 2)["status"], "skipped")
        self.assertEqual(ans["data"]["components"][0]["components"][0]["label"], "Đã bỏ qua")
        # the tap stamps decided_at with the real clock; this test lives at the fixed NOW
        self.conn.execute("UPDATE reposts SET decided_at = ? WHERE id = 2", (NOW.isoformat(timespec="seconds"),))
        self.conn.commit()

        # Product 2 is excluded for cooldown_days (90), and eligible again after
        mid = repost.candidates(self.conn, REPOST_CFG, now=NOW + dt.timedelta(days=30), check=safe)
        self.assertNotIn("2", [p["product_id"] for p in mid])
        after = repost.candidates(self.conn, REPOST_CFG, now=NOW + dt.timedelta(days=91), check=safe)
        self.assertIn("2", [p["product_id"] for p in after])

    def test_offer_claims_day_atomically_caps_daily_rows_and_releases_on_total_failure(self):
        # 3 fresh drafts today -> per_day = 3
        today_ts = NOW.isoformat(timespec="seconds")
        for i in range(3):
            add_draft_at(self.conn, item(f"f{i}", "Brand", f"Fresh {i}, 100 ml", "Shampoo", 4.5, 50, 2.0), today_ts)

        # If every send fails (sent_count == 0), KV_OFFERED_DAY is released so the next run can retry
        def always_fail(channel, card):
            raise RuntimeError("Discord 500")

        self.assertEqual(repost.offer(self.conn, REPOST_CFG, now=NOW, send=always_fail,
                                      create_post=self.create_post, check=safe), 0)
        self.assertIsNone(coupons._kv(self.conn, repost.KV_OFFERED_DAY))

        # An overlapping offer() during send() sees today already claimed and returns 0
        nested_results = []

        def send_with_overlap(channel, card):
            res = self.send(channel, card)
            if len(self.sent) == 1:
                nested_results.append(
                    repost.offer(self.conn, REPOST_CFG, now=NOW, send=self.send,
                                 create_post=self.create_post, check=safe)
                )
            return res

        n = repost.offer(self.conn, REPOST_CFG, now=NOW, send=send_with_overlap,
                         create_post=self.create_post, check=safe)
        self.assertEqual(n, 3)
        self.assertEqual(nested_results, [0])
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.sent), 3)

        # Even if KV_OFFERED_DAY is cleared manually, today's already-inserted rows cap the daily total
        self.conn.execute("DELETE FROM kv WHERE key = ?", (repost.KV_OFFERED_DAY,))
        self.conn.commit()
        self.assertEqual(repost.offer(self.conn, REPOST_CFG, now=NOW, send=self.send,
                                      create_post=self.create_post, check=safe), 0)
        self.assertEqual(len(self.sent), 3)

    def test_recover_stale_marks_stuck_drafting_rows_failed(self):
        repost.setup(self.conn)
        old_ts = (NOW - dt.timedelta(minutes=repost.STALE_MINUTES + 5)).isoformat(timespec="seconds")
        fresh_ts = (NOW - dt.timedelta(minutes=2)).isoformat(timespec="seconds")
        pub_ts = (NOW - dt.timedelta(days=45)).isoformat(timespec="seconds")
        p_json = json.dumps(self.products[0])
        cur1 = self.conn.execute(
            "INSERT INTO reposts (created_at, store, product_id, source_draft_id, last_published_at, product, status, claimed_at) "
            "VALUES (?, 'dm', '1', 1, ?, ?, 'drafting', ?)", (old_ts, pub_ts, p_json, old_ts),
        )
        cur2 = self.conn.execute(
            "INSERT INTO reposts (created_at, store, product_id, source_draft_id, last_published_at, product, status, claimed_at) "
            "VALUES (?, 'dm', '2', 2, ?, ?, 'drafting', ?)", (fresh_ts, pub_ts, p_json, fresh_ts),
        )
        self.conn.commit()
        stale_id, fresh_id = cur1.lastrowid, cur2.lastrowid

        recovered = repost.recover_stale(self.conn, now=NOW)
        self.assertEqual(recovered, [stale_id])
        self.assertEqual(repost.get(self.conn, stale_id)["status"], "failed")
        self.assertEqual(repost.get(self.conn, fresh_id)["status"], "drafting")

    def test_make_chosen_handles_make_draft_exception_and_continues(self):
        repost.offer(self.conn, REPOST_CFG, now=NOW, send=self.send, create_post=self.create_post, check=safe)
        self.tap("bb|rep|1|repost|", message_id="m1")
        self.tap("bb|rep|2|repost|", message_id="m2")

        def flaky_make_draft(product, cfg):
            if product["product_id"] == "1":
                raise RuntimeError("llm down")
            return {"product": product, "quote": {}, "draft": {"captions": [{"style": "a", "text": "ok"}]}, "warnings": []}

        made = repost.make_chosen(self.conn, REPOST_CFG, flaky_make_draft)
        self.assertEqual(len(made), 1)
        row1 = repost.get(self.conn, 1)
        row2 = repost.get(self.conn, 2)
        self.assertEqual(row1["status"], "failed")
        self.assertIn("llm down", row1["note"])
        self.assertEqual(row2["status"], "done")
        self.assertEqual(row2["draft_id"], made[0])

    def test_cmd_refill_ignores_rejected_repost_drafts(self):
        today_ts = db.now()
        add_draft_at(self.conn, item("d1", "Balea", "Shampoo A, 300 ml", "Shampoo", 4.7, 500, 1.45),
                     today_ts, status="pending")
        add_draft_at(self.conn, self.products[0], today_ts, status="rejected", repost_of=1)
        with mock.patch.object(cli, "daily_running", return_value=False), \
                mock.patch.object(shortlist, "pick") as pick:
            self.assertEqual(cli.cmd_refill(REPOST_CFG, self.conn), [])
        pick.assert_not_called()


if __name__ == "__main__":
    unittest.main()
