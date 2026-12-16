"""Owner 2026-12-09: one post per line with up to 4 versions (scents, hair types), one image each;
products the owner cannot buy in her Wiesbaden dm stores are never posted."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

from babebasket import buttons, cli, db, discord, llm, meta, shortlist, threads
from babebasket.stores import dm
from tests.test_gift_photos import png_rgba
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


def multi_variant_product(n_variants=4):
    names = ["Cremedusche Honig, 300 ml", "Cremedusche Kokos, 300 ml",
             "Cremedusche Mango, 300 ml", "Cremedusche Vanille, 300 ml"]
    return {
        "store": "dm", "product_id": "1", "brand": "Balea", "name": "Cremedusche Lemon, 300 ml",
        "price_eur": 0.55, "image_url": "https://img/1", "product_url": "https://www.dm.de/p/d/1/",
        "variants": [
            {"store": "dm", "product_id": str(i + 2), "brand": "Balea", "name": names[i],
             "price_eur": 0.55, "rating": 4.7, "review_count": 90,
             "image_url": f"https://img/{i + 2}", "product_url": f"https://www.dm.de/p/d/{i + 2}/"}
            for i in range(n_variants)
        ],
    }


class VariantCarouselFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.cfg = {
            "discord": {"channel_id": "CH", "owner_user_ids": ["42"], "forum_channel_id": "500", "buttons": True},
            "image": {"enabled": True, "max_per_day": 10, "max_per_post": 2},
            "threads": {"enabled": True},
            "facebook": {"enabled": True},
            "instagram": {"enabled": False},
        }
        self.cards = []
        self.replies = []
        self.fail_ids = set()
        self.build_calls = []
        self.jpg = png_rgba()

        def fake_build(payload, out, cfg, ai=True, feedback="", previous=None, **kw):
            pid = payload["product"]["product_id"]
            self.build_calls.append({"pid": pid, "ai": ai, "feedback": feedback, "previous": previous})
            out = Path(out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(self.jpg)
            if ai and pid in self.fail_ids:
                payload["image_path"], payload["image_source"] = str(out), "fallback"
                return str(out)
            scene_path = out.with_name(out.stem + "-scene.png")
            scene_path.write_bytes(f"scene-{pid}".encode())
            payload["image_path"], payload["image_source"] = str(out), "gemini" if ai else "fallback"
            payload["scene_path"] = str(scene_path)
            return str(out)

        def fake_post_image_card(channel, card, path, edits_left, extra=None, **kw):
            mid = str(1000 + len(self.cards) + 1)
            self.cards.append({"id": mid, "card": card, "path": path, "extra": list(extra or []),
                               "components": kw.get("components")})
            return mid

        self.addCleanup(setattr, discord, "BUTTON_TAPS", {})
        real_owner_taps = discord.owner_taps

        def fake_owner_taps(channel_id, message_id, emojis, owners):
            if str(message_id) in discord.BUTTON_TAPS:
                return real_owner_taps(channel_id, message_id, emojis, owners)
            return set()

        for patch in (
            mock.patch.object(cli, "DATA", self.data),
            mock.patch.object(cli, "build_image", side_effect=fake_build),
            mock.patch.object(cli, "fetch_bytes", return_value=self.jpg),
            mock.patch.object(discord, "post_image_card", side_effect=fake_post_image_card),
            mock.patch.object(discord, "write_photo_picker", return_value="PICKER"),
            mock.patch.object(discord, "mark_old_image_card"),
            mock.patch.object(discord, "archive_thread"),
            mock.patch.object(discord, "_react"),
            mock.patch.object(discord, "owner_taps", side_effect=fake_owner_taps),
            mock.patch.object(discord, "reply", side_effect=lambda ch, mid, text, **kw: self.replies.append(text) or "R"),
            mock.patch.object(discord, "unreact"),
        ):
            self.enterContext(patch)

    def add_approved(self, n_variants=3):
        payload = {"product": multi_variant_product(n_variants), "quote": {}, "warnings": [],
                   "forum": True, "thread_id": "777",
                   "draft": {"captions": [{"style": "a", "text": "Sữa tắm Balea thơm quá 💗"}]}}
        draft_id = db.add_draft(self.conn, "dm", "1", payload)
        db.set_status(self.conn, draft_id, "approved", discord_message_id="777", chosen_caption=1)
        return draft_id

    def row(self, draft_id):
        r = self.conn.execute("SELECT status, payload FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        return r["status"], json.loads(r["payload"])

    def check_images(self, cfg=None):
        notes = {"text": "", "last_id": None, "unreadable": False, "messages": []}
        with mock.patch.object(discord, "read_image_feedback", return_value=notes):
            cli.cmd_check_images(cfg or self.cfg, self.conn)

    def test_multi_variant_carousel_publishes_all_pages_in_order_on_threads_facebook_and_instagram(self):
        draft_id = self.add_approved(n_variants=3)  # 4 pages total: main + 3 variants
        cli.cmd_images(self.cfg, self.conn)
        status, payload = self.row(draft_id)
        self.assertEqual(status, "image_pending")
        self.assertEqual(payload["supporting_attached"], 3)
        self.assertEqual([s["status"] for s in payload["variant_states"]], ["ok", "ok", "ok"])
        card_id = payload["image_message_id"]

        # Owner approves on button card
        buttons.handle(self.conn, {"type": 3, "data": {"custom_id": f"bb|img|{draft_id}|approve|"},
                                   "user_id": "42", "message_id": card_id}, ["42"])
        self.check_images()
        self.assertEqual(self.row(draft_id)[0], "ready")

        cdn_urls = ["https://cdn/post.jpg", "https://cdn/support-1.jpg",
                    "https://cdn/support-2.jpg", "https://cdn/support-3.jpg"]
        discord_msg = {"embeds": [{"image": {"url": u}} for u in cdn_urls]}

        # Threads + Facebook + Instagram (enabled only in this test cfg) using the real publish functions + fake HTTP
        pub_cfg = {**self.cfg, "instagram": {"enabled": True}}
        threads_calls = []

        def fake_threads_req(url, method="GET", **kw):
            u = urlsplit(url)
            params = dict(parse_qsl(u.query))
            threads_calls.append((method, u.path.removeprefix("/v1.0/"), params))
            if u.path.endswith("/me"):
                return {"id": "TU"}
            if method == "POST" and u.path.endswith("/threads"):
                return {"id": f"TC{len(threads_calls)}"}
            if method == "POST" and u.path.endswith("/threads_publish"):
                return {"id": "TM"}
            if params.get("fields") == "permalink":
                return {"permalink": "https://threads/p"}
            return {"status": "FINISHED"}

        meta_calls = []

        def fake_meta_req(url, method="GET", **kw):
            u = urlsplit(url)
            params = dict(parse_qsl(u.query))
            path = u.path.removeprefix("/v21.0/")
            meta_calls.append((method, path, params))
            if path == "IG/media":
                return {"id": f"IC{len(meta_calls)}"}
            if path == "IG/media_publish":
                return {"id": "IM"}
            if path == "FB/photos":
                return {"id": f"FP{len(meta_calls)}"}
            if path == "FB/feed":
                return {"id": "FM"}
            if params.get("fields") == "status_code":
                return {"status_code": "FINISHED"}
            return {"permalink": "https://ig/p", "permalink_url": "https://fb/p"}

        secrets = {"THREADS_ACCESS_TOKEN": "t", "INSTAGRAM_USER_ID": "IG",
                   "FACEBOOK_PAGE_ID": "FB", "META_PAGE_ACCESS_TOKEN": "m"}
        with mock.patch.object(discord, "_call", return_value=discord_msg), \
                mock.patch.object(threads, "maybe_refresh", return_value=False), \
                mock.patch.object(threads, "token", return_value="t"), \
                mock.patch.object(threads, "request_json", side_effect=fake_threads_req), \
                mock.patch.object(meta, "maybe_refresh_instagram", return_value=False), \
                mock.patch.object(meta.config, "secret", side_effect=secrets.__getitem__), \
                mock.patch.object(meta.config, "load_dotenv"), \
                mock.patch.dict(meta.os.environ, {"META_PAGE_ACCESS_TOKEN": "m"}, clear=True), \
                mock.patch.object(meta, "request_json", side_effect=fake_meta_req):
            cli.cmd_publish(pub_cfg, self.conn)

        self.assertEqual(self.row(draft_id)[0], "published")
        # Threads: 4 carousel children in exact order, then 1 CAROUSEL container
        t_children = [p["image_url"] for m, path, p in threads_calls
                      if m == "POST" and path == "TU/threads" and p.get("is_carousel_item") == "true"]
        self.assertEqual(t_children, cdn_urls)
        t_carousel = [p for m, path, p in threads_calls if m == "POST" and p.get("media_type") == "CAROUSEL"]
        self.assertEqual(len(t_carousel), 1)
        self.assertEqual(len(t_carousel[0]["children"].split(",")), 4)
        # Instagram: 4 carousel children in exact order, then 1 CAROUSEL container
        ig_children = [p["image_url"] for m, path, p in meta_calls
                       if m == "POST" and path == "IG/media" and p.get("is_carousel_item") == "true"]
        self.assertEqual(ig_children, cdn_urls)
        ig_carousel = [p for m, path, p in meta_calls if m == "POST" and p.get("media_type") == "CAROUSEL"]
        self.assertEqual(len(ig_carousel), 1)
        self.assertEqual(len(ig_carousel[0]["children"].split(",")), 4)
        # Facebook: 4 unpublished photos in exact order, then 1 feed post attaching all 4
        fb_uploads = [p["url"] for m, path, p in meta_calls
                      if m == "POST" and path == "FB/photos" and p.get("published") == "false"]
        self.assertEqual(fb_uploads, cdn_urls)
        fb_feed = [p for m, path, p in meta_calls if m == "POST" and path == "FB/feed"]
        self.assertEqual(len(fb_feed), 1)
        self.assertTrue(all(f"attached_media[{i}]" in fb_feed[0] for i in range(4)))

    def test_failed_variant_pages_are_recorded_shown_on_card_and_never_attached_as_plain(self):
        self.fail_ids = {"3", "5"}  # Trang 3 (pid 3) and Trang 5 (pid 5) fail
        draft_id = self.add_approved(n_variants=4)
        cli.cmd_images(self.cfg, self.conn)
        _, payload = self.row(draft_id)
        self.assertEqual([(s["page"], s["status"]) for s in payload["variant_states"]],
                         [(2, "ok"), (3, "failed"), (4, "ok"), (5, "failed")])
        # Only the 2 ok variant pages are attached (no plain backgrounds!)
        self.assertEqual(len(payload["variant_pages"]), 2)
        self.assertEqual(payload["supporting_attached"], 2)
        self.assertEqual(len(self.cards[0]["extra"]), 2)
        self.assertIn("Trang 3, 5 chưa vẽ được", self.cards[0]["card"]["content"])
        # Buttons include 🔄 Trang 3 and 🔄 Trang 5 in BLUE
        row2 = self.cards[0]["components"][1]["components"]
        by_label = {b["label"]: (b["emoji"]["name"], b["style"]) for b in row2}
        self.assertEqual(by_label["Trang 3"], ("🔄", buttons.BLUE))
        self.assertEqual(by_label["Trang 5"], ("🔄", buttons.BLUE))
        self.assertEqual(by_label["Trang 2"], ("🔄", buttons.GREY))
        # Main image's per-post counter only counts the main image, not the 4 variant calls
        self.assertEqual(db.image_calls_for(self.conn, draft_id), 1)
        self.assertEqual(db.image_calls_today(self.conn), 5)

    def test_per_page_retry_and_edit_make_one_call_and_respect_daily_cap_not_per_post(self):
        self.fail_ids = {"3", "5"}
        draft_id = self.add_approved(n_variants=4)
        cli.cmd_images(self.cfg, self.conn)
        _, payload = self.row(draft_id)
        card1 = payload["image_message_id"]
        calls_before = len(self.build_calls)
        per_post_before = db.image_calls_for(self.conn, draft_id)
        today_before = db.image_calls_today(self.conn)

        # Retry Trang 3 -> succeeds now
        self.fail_ids = {"5"}
        buttons.handle(self.conn, {"type": 3, "data": {"custom_id": f"bb|img|{draft_id}|vretry|3"},
                                   "user_id": "42", "message_id": card1}, ["42"])
        self.check_images()
        self.assertEqual(len(self.build_calls), calls_before + 1)
        self.assertEqual(self.build_calls[-1]["pid"], "3")
        self.assertEqual(db.image_calls_for(self.conn, draft_id), per_post_before)  # NOT counted against max_per_post
        self.assertEqual(db.image_calls_today(self.conn), today_before + 1)        # counted against daily cap
        _, payload = self.row(draft_id)
        self.assertEqual([(s["page"], s["status"]) for s in payload["variant_states"]],
                         [(2, "ok"), (3, "ok"), (4, "ok"), (5, "failed")])
        self.assertEqual(payload["supporting_attached"], 3)
        self.assertIn("Trang 5 chưa vẽ được", self.cards[-1]["card"]["content"])
        self.assertNotIn("Trang 3, 5", self.cards[-1]["card"]["content"])

        # Edit Trang 2 with a note -> passes previous scene and feedback, makes 1 call
        card2 = payload["image_message_id"]
        modal = buttons.handle(self.conn, {"type": 3, "data": {"custom_id": f"bb|img|{draft_id}|vedit|2"},
                                           "user_id": "42", "message_id": card2}, ["42"])
        sent = {"custom_id": modal["data"]["custom_id"],
                "components": [{"type": 1, "components": [{"type": 4, "custom_id": "text", "value": "nền sáng hơn"}]}]}
        buttons.handle(self.conn, {"type": 5, "data": sent, "user_id": "42"}, ["42"])
        self.check_images()
        self.assertEqual(self.build_calls[-1]["pid"], "2")
        self.assertEqual(self.build_calls[-1]["feedback"], "nền sáng hơn")
        self.assertEqual(self.build_calls[-1]["previous"], b"scene-2")
        self.assertEqual(db.image_calls_for(self.conn, draft_id), per_post_before)
        self.assertEqual(db.image_calls_today(self.conn), today_before + 2)

        # Exhaust daily cap: next variant retry is refused with no Gemini call
        capped_cfg = {**self.cfg, "image": {**self.cfg["image"], "max_per_day": db.image_calls_today(self.conn)}}
        card3 = self.row(draft_id)[1]["image_message_id"]
        buttons.handle(self.conn, {"type": 3, "data": {"custom_id": f"bb|img|{draft_id}|vretry|5"},
                                   "user_id": "42", "message_id": card3}, ["42"])
        calls_now = len(self.build_calls)
        self.check_images(cfg=capped_cfg)
        self.assertEqual(len(self.build_calls), calls_now)
        self.assertTrue(any("hết lượt vẽ ảnh AI hôm nay" in r for r in self.replies))

    def test_approving_with_failed_pages_skips_them_and_says_so(self):
        self.fail_ids = {"3", "5"}
        draft_id = self.add_approved(n_variants=4)
        cli.cmd_images(self.cfg, self.conn)
        card_id = self.row(draft_id)[1]["image_message_id"]

        buttons.handle(self.conn, {"type": 3, "data": {"custom_id": f"bb|img|{draft_id}|approve|"},
                                   "user_id": "42", "message_id": card_id}, ["42"])
        self.check_images()
        self.assertEqual(self.row(draft_id)[0], "ready")
        self.assertTrue(any("bỏ qua Trang 3, 5 chưa vẽ được" in r for r in self.replies))

        # Publish sends only page 1 + the 2 ok variant pages (never plain backgrounds)
        cdn_urls = ["https://cdn/post.jpg", "https://cdn/support-1.jpg", "https://cdn/support-2.jpg"]
        with mock.patch.object(discord, "card_image_urls", return_value=cdn_urls), \
                mock.patch.object(threads, "maybe_refresh", return_value=False), \
                mock.patch.object(threads, "publish", return_value={"id": "T", "permalink": "https://t/p"}) as t_pub, \
                mock.patch.object(meta, "facebook_publish", return_value={"id": "F", "permalink": "https://fb/p"}) as fb_pub:
            cli.cmd_publish(self.cfg, self.conn)
        t_pub.assert_called_once_with("Sữa tắm Balea thơm quá 💗", cdn_urls[0], extra_images=cdn_urls[1:])
        fb_pub.assert_called_once_with("Sữa tắm Balea thơm quá 💗", cdn_urls[0], extra_images=cdn_urls[1:])

    def test_page_1_failed_keeps_existing_behaviour(self):
        self.fail_ids = {"1"}  # only page 1 fails; variants 2, 3 succeed
        draft_id = self.add_approved(n_variants=2)
        cli.cmd_images(self.cfg, self.conn)
        _, payload = self.row(draft_id)
        self.assertEqual(payload["image_source"], "fallback")
        self.assertEqual([s["status"] for s in payload["variant_states"]], ["ok", "ok"])
        self.assertEqual(payload["supporting_attached"], 2)
        card_id = payload["image_message_id"]
        buttons.handle(self.conn, {"type": 3, "data": {"custom_id": f"bb|img|{draft_id}|approve|"},
                                   "user_id": "42", "message_id": card_id}, ["42"])
        self.check_images()
        self.assertEqual(self.row(draft_id)[0], "ready")
        self.assertFalse(any("bỏ qua Trang" in r for r in self.replies))

    def test_relettering_legacy_draft_without_variant_states_does_not_generate_plain_variants(self):
        scene = self.data / "images" / "draft-1-scene.png"
        scene.parent.mkdir(parents=True, exist_ok=True)
        scene.write_bytes(self.jpg)
        hero = self.data / "images" / "draft-1-v1.jpg"
        hero.write_bytes(self.jpg)
        payload = {
            "product": multi_variant_product(2), "quote": {}, "warnings": [],
            "forum": True, "thread_id": "777", "style": "k0",
            "image_path": str(hero), "scene_path": str(scene), "image_source": "gemini",
            "image_message_id": "888", "image_versions": 1, "photo_rule": "variants",
            "draft": {"captions": [{"style": "a", "text": "Sữa tắm Balea"}]},
        }
        draft_id = db.add_draft(self.conn, "dm", "1", payload)
        db.set_status(self.conn, draft_id, "image_pending", discord_message_id="777", chosen_caption=1)
        row = self.conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()

        def fake_reletter(p, out):
            out = Path(out)
            out.write_bytes(self.jpg)
            p["image_path"] = str(out)
            return str(out)

        with mock.patch.object(cli, "reletter", side_effect=fake_reletter):
            cli.send_image_card(self.cfg, self.conn, row, payload, ai=False, text="Tiêu đề mới\nÝ 1")

        self.assertEqual(self.build_calls, [])
        _, updated = self.row(draft_id)
        self.assertNotIn("variant_states", updated)
        self.assertEqual(updated.get("variant_pages") or [], [])
        self.assertEqual(updated["supporting_attached"], 0)

    def test_variant_regeneration_recovers_via_unposted_image_when_card_upload_fails(self):
        self.fail_ids = {"3"}
        draft_id = self.add_approved(n_variants=3)
        cli.cmd_images(self.cfg, self.conn)
        card1 = self.row(draft_id)[1]["image_message_id"]
        self.assertEqual(self.row(draft_id)[1]["supporting_attached"], 2)

        # Retry Trang 3: Gemini succeeds, but uploading the replacement card fails with HTTP 500
        self.fail_ids = set()
        buttons.handle(self.conn, {"type": 3, "data": {"custom_id": f"bb|img|{draft_id}|vretry|3"},
                                   "user_id": "42", "message_id": card1}, ["42"])
        calls_before = len(self.build_calls)
        with mock.patch.object(discord, "post_image_card", side_effect=RuntimeError("HTTP 500")):
            self.check_images()

        self.assertEqual(len(self.build_calls), calls_before + 1)
        _, payload = self.row(draft_id)
        self.assertIsNotNone(payload.get("unposted_image"))
        self.assertEqual([(s["page"], s["status"]) for s in payload["variant_states"]],
                         [(2, "ok"), (3, "ok"), (4, "ok")])

        # Next check retries posting the saved card without calling Gemini again
        self.check_images()
        self.assertEqual(len(self.build_calls), calls_before + 1)
        _, payload = self.row(draft_id)
        self.assertNotIn("unposted_image", payload)
        self.assertEqual(payload["supporting_attached"], 3)
        self.assertEqual(len(self.cards[-1]["extra"]), 3)
        self.assertNotEqual(payload["image_message_id"], card1)

    def test_variant_regeneration_failure_on_ok_page_preserves_old_image(self):
        draft_id = self.add_approved(n_variants=2)
        cli.cmd_images(self.cfg, self.conn)
        _, payload = self.row(draft_id)
        old_page2 = dict(payload["variant_states"][0])
        card1 = payload["image_message_id"]

        # Retry Trang 2, but Gemini fails this time -> old image is preserved
        self.fail_ids = {"2"}
        buttons.handle(self.conn, {"type": 3, "data": {"custom_id": f"bb|img|{draft_id}|vretry|2"},
                                   "user_id": "42", "message_id": card1}, ["42"])
        self.check_images()
        _, updated = self.row(draft_id)
        self.assertEqual(updated["variant_states"][0], old_page2)
        self.assertEqual(updated["supporting_attached"], 2)
        self.assertIn("giữ ảnh cũ", self.cards[-1]["card"]["content"])

    def test_legacy_draft_without_variant_states_works_with_helpers_and_approval(self):
        v1_path = self.data / "images" / "legacy-v1.jpg"
        v1_path.parent.mkdir(parents=True, exist_ok=True)
        v1_path.write_bytes(self.jpg)
        v1_uri = v1_path.resolve().as_uri()
        payload = {
            "product": multi_variant_product(2), "quote": {}, "warnings": [],
            "forum": True, "thread_id": "777",
            "image_path": str(v1_path), "image_source": "gemini", "image_message_id": "888",
            "variant_pages": [v1_uri], "supporting": [v1_uri],
            "draft": {"captions": [{"style": "a", "text": "Sữa tắm Balea"}]},
        }
        draft_id = db.add_draft(self.conn, "dm", "1", payload)
        db.set_status(self.conn, draft_id, "image_pending", discord_message_id="777", chosen_caption=1)
        buttons.register(self.conn, "888", draft_id, buttons.IMAGE, edits_left=2, has_text=False)

        self.assertEqual([(s["page"], s["status"], s["url"]) for s in cli.variant_states(payload)],
                         [(2, "ok", v1_uri)])
        self.assertEqual(cli.failed_variant_pages(payload), [])
        self.assertEqual(cli.variant_button_info(payload),
                         [{"page": 2, "status": "ok", "name": "Cremedusche Honig, 300 ml"}])

        buttons.handle(self.conn, {"type": 3, "data": {"custom_id": f"bb|img|{draft_id}|approve|"},
                                   "user_id": "42", "message_id": "888"}, ["42"])
        self.check_images()
        self.assertEqual(self.row(draft_id)[0], "ready")


if __name__ == "__main__":
    unittest.main()
