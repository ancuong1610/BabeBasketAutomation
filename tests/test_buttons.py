"""Button cards: taps recorded by the bot, read by `check` like reactions, pop-up notes for image edits."""

import json
import unittest
from unittest import mock

from babebasket import buttons, cli, db, discord

FORUM = "500"
OWNER = "42"
CFG = {"discord": {"channel_id": "100", "owner_user_ids": [OWNER], "forum_channel_id": FORUM, "buttons": True},
       "image": {"default_style": "k0"}}


def pending_draft(conn, message_id="777"):
    payload = {"product": {"store": "dm", "product_id": "p1", "brand": "Balea", "name": "Haaröl"},
               "quote": {}, "warnings": [], "forum": True, "thread_id": message_id,
               "draft": {"captions": [{"style": "a", "text": "x"}, {"style": "b", "text": "y"}]}}
    draft_id = db.add_draft(conn, "dm", "p1", payload)
    db.set_status(conn, draft_id, "pending", discord_message_id=message_id)
    buttons.register(conn, message_id, draft_id, buttons.CAPTION, n=2)
    return draft_id


def tap(conn, draft_id, action, value="", message_id="777", user=OWNER, kind="cap"):
    data = {"custom_id": f"bb|{kind}|{draft_id}|{action}|{value}"}
    return buttons.handle(conn, {"type": 3, "data": data, "user_id": user, "message_id": message_id}, [OWNER])


def labels(components):
    return [(b.get("label"), b.get("emoji", {}).get("name"), b["style"], b["disabled"])
            for row in components for b in row["components"]]


class CaptionButtonsTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.draft = pending_draft(self.conn)

    def test_taps_update_the_card_in_place_and_read_like_reactions(self):
        answer = tap(self.conn, self.draft, "caption", "2")
        self.assertEqual(answer["type"], 7)
        self.assertIn((None, "2️⃣", buttons.GREEN, False), labels(answer["data"]["components"]))
        tap(self.conn, self.draft, "style", "k4")
        answer = tap(self.conn, self.draft, "approve")
        shown = labels(answer["data"]["components"])
        self.assertTrue(all(disabled for *_, disabled in shown))   # decided: nothing left to tap
        self.assertIn(("Đã duyệt · caption 2", "✅", buttons.GREEN, True), shown)

        discord.BUTTON_TAPS = buttons.emoji_taps(self.conn)
        self.addCleanup(setattr, discord, "BUTTON_TAPS", {})
        with mock.patch.object(discord, "_call") as api:              # no Discord read at all
            decision = discord.read_decision("777", "777", 2, [OWNER])
        api.assert_not_called()
        self.assertEqual((decision["status"], decision["caption"], decision["style"]), ("approved", 2, "k4"))

    def test_no_tap_is_no_decision_and_a_style_tap_twice_clears_it(self):
        tap(self.conn, self.draft, "style", "k1")
        tap(self.conn, self.draft, "style", "k1")
        discord.BUTTON_TAPS = buttons.emoji_taps(self.conn)
        self.addCleanup(setattr, discord, "BUTTON_TAPS", {})
        self.assertIsNone(discord.read_decision("777", "777", 2, [OWNER]))
        self.assertEqual(discord.BUTTON_TAPS["777"], set())

    def test_photo_button_asks_for_a_photo_without_approving(self):
        tap(self.conn, self.draft, "photo")
        discord.BUTTON_TAPS = buttons.emoji_taps(self.conn)
        self.addCleanup(setattr, discord, "BUTTON_TAPS", {})
        self.assertEqual(discord.read_decision("777", "777", 2, [OWNER]), {"status": "pending", "photo": True})

    def test_only_the_owner_and_only_the_live_card(self):
        self.assertEqual(tap(self.conn, self.draft, "approve", user="9")["data"]["flags"], 64)
        db.set_status(self.conn, self.draft, "rejected")
        answer = tap(self.conn, self.draft, "approve")
        self.assertEqual(answer["type"], 4)                            # a private note, nothing recorded
        self.assertIsNone(buttons.state(self.conn, "777").get("decision"))


class ImageButtonsTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.draft = pending_draft(self.conn)
        payload = json.loads(self.conn.execute("SELECT payload FROM drafts").fetchone()[0])
        payload["image_message_id"] = "888"
        db.set_status(self.conn, self.draft, "image_pending", payload=json.dumps(payload))
        buttons.register(self.conn, "888", self.draft, buttons.IMAGE, edits_left=2, has_text=True)

    def test_edit_opens_a_popup_and_its_text_is_handed_to_check_once(self):
        answer = tap(self.conn, self.draft, "edit", message_id="888", kind="img")
        self.assertEqual(answer["type"], 9)
        sent = {"custom_id": answer["data"]["custom_id"],
                "components": [{"type": 1, "components": [{"type": 4, "custom_id": "text", "value": "nền sáng hơn"}]}]}
        reply = buttons.handle(self.conn, {"type": 5, "data": sent, "user_id": OWNER}, [OWNER])
        self.assertEqual(reply["data"]["flags"], 64)
        note = buttons.pending_note(self.conn, "888", None)
        self.assertEqual((note["kind"], note["text"]), ("edit", "nền sáng hơn"))
        self.assertIsNone(buttons.pending_note(self.conn, "888", buttons.note_key("888", note)))

    def test_a_first_note_on_a_replacement_card_is_not_mistaken_for_a_handled_one(self):
        buttons.register(self.conn, "889", self.draft, buttons.IMAGE, edits_left=2, has_text=False, retry=True)
        seen_on_old_card = buttons.note_key("888", {"id": 1})
        st = buttons.state(self.conn, "889")
        st["note"] = {"id": 1, "kind": "retry", "text": ""}
        buttons._save(self.conn, "889", st)
        self.assertIsNotNone(buttons.pending_note(self.conn, "889", seen_on_old_card))

    def test_image_card_buttons_follow_edits_left_and_text(self):
        shown = [label for label, *_ in labels(buttons.image_components(1, edits_left=0, has_text=False))]
        self.assertEqual(shown, ["Vào kho", "Bỏ"])
        shown = [label for label, *_ in labels(buttons.image_components(1, edits_left=2, has_text=True))]
        self.assertEqual(shown, ["Vào kho", "Bỏ", "Sửa ảnh (2)", "Đổi chữ"])

    def test_retry_button_only_shows_when_there_is_no_ai_image_and_tries_are_left(self):
        shown = [label for label, *_ in labels(buttons.image_components(1, edits_left=2, has_text=False, retry=True))]
        self.assertEqual(shown, ["Vào kho", "Bỏ", "Thử lại ảnh AI", "Sửa ảnh (2)"])
        shown = [label for label, *_ in labels(buttons.image_components(1, edits_left=0, has_text=False, retry=True))]
        self.assertEqual(shown, ["Vào kho", "Bỏ"])
        shown = [label for label, *_ in labels(buttons.image_components(1, edits_left=2, has_text=False))]
        self.assertNotIn("Thử lại ảnh AI", shown)

    def test_retry_tap_hands_check_one_note_with_no_text_and_can_be_tapped_again_after_it_was_handled(self):
        answer = tap(self.conn, self.draft, "retry", message_id="888", kind="img")
        self.assertEqual(answer["type"], 4)
        note = buttons.pending_note(self.conn, "888", None)
        self.assertEqual((note["kind"], note["text"]), ("retry", ""))
        seen = buttons.note_key("888", note)
        self.assertIsNone(buttons.pending_note(self.conn, "888", seen))
        tap(self.conn, self.draft, "retry", message_id="888", kind="img")   # the owner asks again later
        self.assertIsNotNone(buttons.pending_note(self.conn, "888", seen))

    def test_retry_survives_a_redraw_and_is_refused_on_an_old_card(self):
        buttons.register(self.conn, "888", self.draft, buttons.IMAGE, edits_left=2, has_text=False, retry=True)
        st = buttons.state(self.conn, "888")
        self.assertIn("Thử lại ảnh AI", [l for l, *_ in labels(buttons._redraw(st))])
        payload = json.loads(self.conn.execute("SELECT payload FROM drafts").fetchone()[0])
        payload["image_message_id"] = "999"
        db.set_payload(self.conn, self.draft, payload)
        self.assertEqual(tap(self.conn, self.draft, "retry", message_id="888", kind="img")["type"], 4)
        self.assertIsNone(buttons.pending_note(self.conn, "888", None))

    def test_accept_reads_as_approve(self):
        tap(self.conn, self.draft, "approve", message_id="888", kind="img")
        self.assertEqual(buttons.emoji_taps(self.conn)["888"], {"✅"})

    def test_an_old_image_card_is_refused(self):
        payload = json.loads(self.conn.execute("SELECT payload FROM drafts").fetchone()[0])
        payload["image_message_id"] = "999"
        db.set_payload(self.conn, self.draft, payload)
        self.assertEqual(tap(self.conn, self.draft, "approve", message_id="888", kind="img")["type"], 4)


class PostWithButtonsTest(unittest.TestCase):
    def test_new_forum_card_has_buttons_and_no_reactions(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        payload = {"product": {"store": "dm", "product_id": "p1", "brand": "Balea", "name": "Haaröl"},
                   "quote": {}, "warnings": [], "draft": {"captions": [{"style": "a", "text": "x"}] * 4}}
        draft_id = db.add_draft(conn, "dm", "p1", payload)
        calls = []

        def api(method, path, body=None):
            calls.append((method, path, body))
            return {"id": "777"} if method == "POST" else {}

        discord._TAG_IDS[FORUM] = {"Chờ duyệt": "t1"}
        self.addCleanup(discord._TAG_IDS.clear)
        with mock.patch.object(discord, "_call", side_effect=api), mock.patch.object(cli.time, "sleep"), \
                mock.patch.object(discord, "build_card", return_value={"content": "card"}):
            cli.cmd_post(CFG, conn)
        post = next(c for c in calls if c[1] == f"/channels/{FORUM}/threads")
        rows = post[2]["message"]["components"]
        self.assertEqual(len(rows), 3)
        self.assertFalse(any("/reactions/" in c[1] for c in calls))
        self.assertEqual(buttons.state(conn, "777")["draft_id"], draft_id)


if __name__ == "__main__":
    unittest.main()
