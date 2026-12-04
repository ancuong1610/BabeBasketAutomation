"""Randomised publish queue, and reading caption cards with one listing instead of one GET each."""

import datetime as dt
import json
import random
import unittest
from unittest import mock

from babebasket import cli, db, discord, meta, schedule, threads
from tests.test_image_flow import caption_approved

CFG = {"discord": {"channel_id": "100", "owner_user_ids": []},
       "schedule": {"enabled": True, "window_start": "09:00", "window_end": "21:00",
                    "min_gap_minutes": 10, "max_gap_minutes": 45},
       "threads": {"enabled": True}}
BERLIN = schedule.TZ


def at(hour, minute=0, day=10):  # December: Berlin is UTC+1
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=BERLIN).astimezone(dt.timezone.utc)


class SlotTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)

    def test_slots_are_at_least_min_gap_apart_and_random(self):
        now, slots = at(10), []
        for seed in range(30):
            slots.append(schedule.next_slot(CFG, self.conn, now, random.Random(seed)))
        gaps = [(b - a).total_seconds() / 60 for a, b in zip(slots, slots[1:])]
        self.assertTrue(all(g >= 10 for g in gaps if g < 600), gaps)   # >600 min = rolled over to the next day
        self.assertGreater(len({round(g) for g in gaps}), 5)            # not a fixed interval

    def test_slots_stay_inside_the_window_and_roll_over(self):
        now, slots = at(19, 30), []
        for seed in range(20):
            slots.append(schedule.next_slot(CFG, self.conn, now, random.Random(seed)))
        for slot in slots:
            local = slot.astimezone(BERLIN).time()
            self.assertTrue(dt.time(9, 0) <= local <= dt.time(21, 0), local)
        self.assertGreater(slots[-1].astimezone(BERLIN).date(), now.astimezone(BERLIN).date())

    def test_night_approval_waits_for_the_morning(self):
        slot = schedule.next_slot(CFG, self.conn, at(2), random.Random(1))
        self.assertGreaterEqual(slot.astimezone(BERLIN).time(), dt.time(9, 0))
        self.assertEqual(slot.astimezone(BERLIN).date(), dt.date(2026, 12, 10))

    def test_due_and_gap(self):
        self.assertTrue(schedule.due({}))                                  # no slot: always due
        self.assertFalse(schedule.due({"publish_at": at(12).isoformat()}, at(11)))
        self.assertTrue(schedule.due({"publish_at": at(12).isoformat()}, at(12, 1)))
        schedule.mark_done(self.conn, at(12))
        self.assertFalse(schedule.gap_passed(CFG, self.conn, at(12, 5)))
        self.assertTrue(schedule.gap_passed(CFG, self.conn, at(12, 10)))


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.ids = []
        for _ in range(3):
            draft_id = caption_approved(self.conn)
            self.ids.append(draft_id)
        self.publish = self.enterContext(mock.patch.object(threads, "publish", return_value={"id": "t", "permalink": "p"}))
        self.enterContext(mock.patch.object(threads, "maybe_refresh", return_value=False))
        self.enterContext(mock.patch.object(discord, "card_image_url", return_value="https://cdn.example/i.jpg"))
        self.enterContext(mock.patch.object(discord, "reply"))
        self.cfg = {**CFG, "discord": {"channel_id": "100", "owner_user_ids": []}}

    def make_ready(self, draft_id, slot):
        row = self.conn.execute("SELECT payload FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        payload = json.loads(row["payload"])
        payload["image_message_id"] = "1001"
        if slot:
            payload["publish_at"] = slot.isoformat()
        db.set_status(self.conn, draft_id, "ready", payload=json.dumps(payload))

    def status(self, draft_id):
        return self.conn.execute("SELECT status FROM drafts WHERE id = ?", (draft_id,)).fetchone()[0]

    def run_publish(self, now):
        real = dt.datetime
        with mock.patch.object(schedule.dt, "datetime", wraps=real) as fake:
            fake.now.return_value = now
            fake.fromisoformat = real.fromisoformat
            fake.combine = real.combine
            cli.cmd_publish(self.cfg, self.conn)

    def test_future_slot_waits_and_due_slot_posts(self):
        self.make_ready(self.ids[0], at(15))
        self.run_publish(at(14))
        self.assertEqual(self.status(self.ids[0]), "ready")
        self.publish.assert_not_called()
        self.run_publish(at(15, 1))
        self.assertEqual(self.status(self.ids[0]), "published")

    def test_overdue_backlog_goes_out_one_at_a_time(self):
        for i in self.ids:
            self.make_ready(i, at(9))
        self.run_publish(at(12))
        self.assertEqual([self.status(i) for i in self.ids], ["published", "ready", "ready"])
        self.run_publish(at(12, 5))                      # inside min gap: still waiting
        self.assertEqual(self.status(self.ids[1]), "ready")
        self.run_publish(at(12, 11))
        self.assertEqual(self.status(self.ids[1]), "published")

    def test_draft_without_slot_posts_immediately(self):
        self.make_ready(self.ids[0], None)
        cli.cmd_publish(self.cfg, self.conn)
        self.assertEqual(self.status(self.ids[0]), "published")


class PrimedCardsTest(unittest.TestCase):
    def tearDown(self):
        discord._PRIMED.clear()

    def test_one_listing_replaces_a_get_per_card(self):
        page = [{"id": "11", "reactions": [{"emoji": {"name": "✅"}, "count": 1, "me": True}]},
                {"id": "12", "reactions": [{"emoji": {"name": "✅"}, "count": 2, "me": True}]}]
        calls = []

        def api(method, path, body=None):
            calls.append(path)
            if "/reactions/" in path:
                return [{"id": "7", "bot": False}]
            return page

        with mock.patch.object(discord, "_call", side_effect=api):
            self.assertEqual(discord.prime_messages("100", ["11", "12"]), 2)
            self.assertEqual(discord.owner_taps("100", "11", ["✅"], []), set())    # only the bot tapped
            self.assertEqual(discord.owner_taps("100", "12", ["✅"], []), {"✅"})   # a human tapped
        self.assertEqual([c for c in calls if c.endswith(("/11", "/12"))], [])       # no per-card GET
        self.assertEqual(sum("?after=" in c for c in calls), 1)

    def test_unlisted_card_falls_back_to_its_own_get(self):
        with mock.patch.object(discord, "_call", return_value={"id": "11", "reactions": []}) as api:
            discord._PRIMED.clear()
            discord.owner_taps("100", "11", ["✅"], [])
        api.assert_called_once_with("GET", "/channels/100/messages/11")


if __name__ == "__main__":
    unittest.main()
