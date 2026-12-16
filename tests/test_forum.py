"""Forum review: one post per draft, status as a tag, short notices deleted, a pinned dashboard."""

import json
import unittest
from unittest import mock

from babebasket import cli, db, discord

FORUM = "500"
CFG = {"discord": {"channel_id": "100", "owner_user_ids": [], "forum_channel_id": FORUM},
       "image": {"default_style": "k0"}}
TAGS = {"Chờ duyệt": "t1", "Chờ ảnh": "t2", "Trong kho": "t3", "Đã đăng": "t4", "Lỗi đăng": "t5", "Đã bỏ": "t6"}


def drafted(conn):
    payload = {"product": {"store": "dm", "product_id": "p1", "brand": "Balea", "name": "Haaröl"},
               "quote": {}, "warnings": [], "draft": {"captions": [{"style": "a", "text": "x"}, {"style": "b", "text": "y"}]}}
    draft_id = db.add_draft(conn, "dm", "p1", payload)
    return draft_id


class ForumTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        discord._TAG_IDS[FORUM] = dict(TAGS)
        self.addCleanup(discord._TAG_IDS.clear)
        self.calls = []
        self.enterContext(mock.patch.object(discord, "_call", side_effect=self.api))
        self.enterContext(mock.patch.object(discord.time, "sleep"))
        self.enterContext(mock.patch.object(cli.time, "sleep"))
        self.enterContext(mock.patch.object(discord, "build_card", return_value={"content": "card"}))

    def api(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "POST" and path == f"/channels/{FORUM}/threads":
            return {"id": "777"}
        if method == "POST" and path.endswith("/messages"):
            return {"id": f"m{len(self.calls)}"}
        return {}

    def row(self, draft_id):
        r = self.conn.execute("SELECT status, discord_message_id, payload FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        return r["status"], r["discord_message_id"], json.loads(r["payload"])

    def test_new_draft_becomes_a_tagged_forum_post(self):
        draft_id = drafted(self.conn)
        cli.cmd_post(CFG, self.conn)
        status, message, payload = self.row(draft_id)
        self.assertEqual((status, message, payload["thread_id"], payload["forum"]), ("pending", "777", "777", True))
        post = next(c for c in self.calls if c[1] == f"/channels/{FORUM}/threads")
        self.assertEqual(post[2]["applied_tags"], ["t1"])
        self.assertTrue(post[2]["name"].startswith(f"#{draft_id} · Balea"))
        self.assertIn(("PUT", "/channels/777/messages/777/reactions/%E2%9C%85/@me", None), self.calls)
        feed = [c for c in self.calls if c[1].startswith("/channels/100/")]   # approval channel = notification feed
        self.assertEqual(len(feed), 1)
        self.assertIn("1 bài mới chờ duyệt", feed[0][2]["content"])
        self.assertIn("<#777>", feed[0][2]["content"])

    def test_caption_decision_is_read_in_the_post_and_the_ack_is_short_lived(self):
        draft_id = drafted(self.conn)
        cli.cmd_post(CFG, self.conn)
        with mock.patch.object(discord, "read_decision", return_value={"status": "rejected", "caption": None}) as read:
            cli.cmd_check(CFG, self.conn)
        self.assertEqual(read.call_args.args[:2], ("777", "777"))
        self.assertEqual(self.row(draft_id)[0], "rejected")
        notice = self.conn.execute("SELECT channel, delete_at FROM notices").fetchone()
        self.assertEqual(notice["channel"], "777")
        self.calls.clear()
        self.assertEqual(cli.sweep_notices(self.conn, now="2999-01-01T00:00:00+00:00"), 1)
        self.assertEqual(self.calls[0][0], "DELETE")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM notices").fetchone()[0], 0)

    def test_tags_follow_status_and_finished_posts_are_archived(self):
        draft_id = drafted(self.conn)
        cli.cmd_post(CFG, self.conn)
        db.set_status(self.conn, draft_id, "ready")
        self.calls.clear()
        cli.sync_forum(CFG, self.conn)                       # in the queue: nothing left to tap, so archived
        self.assertEqual(self.calls, [("PATCH", "/channels/777", {"archived": False, "applied_tags": ["t3"]}),
                                      ("PATCH", "/channels/777", {"archived": True})])
        cli.sync_forum(CFG, self.conn)                       # unchanged: no call
        self.assertEqual(len(self.calls), 2)
        db.set_status(self.conn, draft_id, "published")
        self.calls.clear()
        cli.sync_forum(CFG, self.conn)
        self.assertEqual(self.calls, [("PATCH", "/channels/777", {"archived": False, "applied_tags": ["t4"]}),
                                      ("PATCH", "/channels/777", {"archived": True})])

    def test_a_notice_in_an_archived_thread_is_given_up(self):
        cli.brief(self.conn, "777", "m9", "ok")
        with mock.patch.object(discord, "delete_message",
                               side_effect=RuntimeError('HTTP 400: {"message": "Thread is archived", "code": 50083}')):
            cli.sweep_notices(self.conn, now="2999-01-01T00:00:00+00:00")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM notices").fetchone()[0], 0)

    def test_post_waits_for_its_notices_before_it_is_archived(self):
        draft_id = drafted(self.conn)
        cli.cmd_post(CFG, self.conn)
        cli.brief(self.conn, "777", "777", "ok")
        db.set_status(self.conn, draft_id, "ready")
        self.calls.clear()
        cli.sync_forum(CFG, self.conn)
        self.assertEqual(self.calls, [])                      # its notice could not be deleted once archived
        cli.sweep_notices(self.conn, now="2999-01-01T00:00:00+00:00")
        cli.sync_forum(CFG, self.conn)
        self.assertIn(("PATCH", "/channels/777", {"archived": True}), self.calls)

    def test_styles_sit_on_their_own_message_so_no_reaction_is_folded(self):
        draft_id = drafted(self.conn)
        cli.cmd_post(CFG, self.conn)
        payload = self.row(draft_id)[2]
        on_card = [c[1].split("/reactions/")[1] for c in self.calls if "/messages/777/reactions/" in c[1]]
        self.assertLessEqual(len(on_card), 7)
        picker = payload["style_message_id"]
        on_picker = [c for c in self.calls if f"/messages/{picker}/reactions/" in c[1]]
        self.assertEqual(len(on_picker), len(discord.STYLE_EMOJI))

    def test_style_is_read_from_the_picker_once_approved(self):
        reactions = {"card": [{"emoji": {"name": "2️⃣"}, "count": 2, "me": True},
                              {"emoji": {"name": "✅"}, "count": 2, "me": True}],
                     "pick": [{"emoji": {"name": "🫧"}, "count": 2, "me": True}]}

        def api(method, path, body=None):
            if "/reactions/" in path:
                return [{"id": "9"}]
            return {"reactions": reactions[path.rsplit("/", 1)[1]]}

        with mock.patch.object(discord, "_call", side_effect=api):
            decision = discord.read_decision("777", "card", 2, [], "pick")
        self.assertEqual((decision["caption"], decision["style"]), (2, "k4"))

    def test_dashboard_is_one_post_edited_only_on_change(self):
        drafted(self.conn)
        cli.cmd_post(CFG, self.conn)
        self.calls.clear()
        cli.update_dashboard(CFG, self.conn)
        msg = self.calls[0][2]["message"]
        self.assertIn("Chờ duyệt caption: **1**", msg["content"])
        btn = msg["components"][0]["components"][0]
        self.assertEqual(btn["custom_id"], "bb|ask|0|open|")
        self.assertEqual(btn["label"], "Tôi muốn sản phẩm…")
        self.assertIn(("PATCH", "/channels/777", {"flags": 2}), self.calls)
        self.calls.clear()
        cli.update_dashboard(CFG, self.conn)
        self.assertEqual(self.calls, [])                       # same text + buttons: nothing sent

    def test_existing_dashboard_gets_wish_button_on_next_update(self):
        from babebasket import coupons

        coupons._kv(self.conn, "dashboard_post", "777")
        coupons._kv(self.conn, "dashboard_text", cli.dashboard_text(self.conn))  # old plain-text cache
        cli.update_dashboard(CFG, self.conn)
        edits = [c for c in self.calls if c[1] == "/channels/777/messages/777"]
        self.assertEqual(len(edits), 1)
        method, path, body = edits[0]
        self.assertEqual(method, "PATCH")
        self.assertEqual(body["components"][0]["components"][0]["custom_id"], "bb|ask|0|open|")

    def test_forum_guide_text_links_both_posts_because_only_one_can_be_pinned(self):
        from babebasket import coupons

        cfg = {**CFG, "discord": {**CFG["discord"], "wish_thread_id": "888"}}
        coupons._kv(self.conn, "dashboard_post", "777")
        cli.update_dashboard(cfg, self.conn)
        topics = [c[2]["topic"] for c in self.calls if c[0] == "PATCH" and "topic" in (c[2] or {})]
        self.assertEqual(len(topics), 1)
        self.assertTrue(topics[0].startswith("🔗 Lối tắt: 📊 Tổng quan <#777> · 🔎 Yêu cầu sản phẩm <#888>"))
        self.assertIn("Mỗi bài là một draft", topics[0])

    def test_wish_panel_does_not_pin_a_second_post(self):
        thread = cli.wish_panel(CFG)
        self.assertEqual(thread, "777")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1], f"/channels/{FORUM}/threads")
        btn = self.calls[0][2]["message"]["components"][0]["components"][0]
        self.assertEqual(btn["custom_id"], "bb|ask|0|open|")
        self.assertFalse(any(c[0] == "PATCH" and (c[2] or {}).get("flags") == 2 for c in self.calls))

    def test_without_forum_cards_go_to_the_channel_as_before(self):
        draft_id = drafted(self.conn)
        cfg = {**CFG, "discord": {"channel_id": "100", "owner_user_ids": []}}
        cli.cmd_post(cfg, self.conn)
        self.assertEqual(self.row(draft_id)[1], "m1")
        self.assertNotIn("forum", self.row(draft_id)[2])
        cli.sync_forum(cfg, self.conn)
        cli.update_dashboard(cfg, self.conn)


if __name__ == "__main__":
    unittest.main()
