import datetime as dt
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from babebasket import buttons, cli, db, gemini_web
from tests.test_pipeline import GOOD_DRAFT

CFG = {"image": {"enabled": True, "backend": "gemini_web"}, "shortlist": {}}


def _png(color=(40, 90, 200), size=(300, 400)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def payload(**extra):
    return {"product": {"store": "dm", "product_id": "1", "brand": "Mixa", "name": "Urea",
                        "image_url": "https://img/1.png"}, "draft": GOOD_DRAFT, **extra}


class ReusePrefetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.scene = self.dir / "prefetch-1-scene.png"
        self.scene.write_bytes(_png((9, 9, 9), (928, 1152)))
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def gen(self, packshot, product, cfg, **kw):
        self.calls.append(kw)
        return _png()

    def build(self, pl, **kw):
        return cli.build_image(pl, self.dir / "out.jpg", {}, fetch_bytes=lambda url: _png(), gen=self.gen,
                               describe=lambda *a, **k: "facts", check=lambda *a, **k: {"match": True}, **kw)

    def prefetched(self, **extra):
        return payload(prefetch={"style": "k0", "scene_path": str(self.scene), "facts": "pink bottle",
                                 "fidelity": {"match": True, "problems": []}}, **extra)

    def test_prefetched_scene_is_used_without_calling_gemini(self):
        pl = self.prefetched()
        self.build(pl)
        self.assertEqual(self.calls, [])
        self.assertEqual(pl["image_source"], "gemini")
        self.assertEqual(pl["fidelity"], {"match": True, "problems": []})
        self.assertEqual(pl["packaging_facts"], "pink bottle")

    def test_other_style_ignores_the_prefetch(self):
        pl = self.prefetched(style="k1")
        self.build(pl)
        self.assertEqual(len(self.calls), 1)

    def test_a_retry_or_edit_never_reuses_the_prefetch(self):
        pl = self.prefetched(image_versions=1)
        self.build(pl)
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("prefetch", pl)
        pl = self.prefetched()
        self.build(pl, feedback="brighter")
        self.assertEqual(len(self.calls), 1 + 1)

    def test_missing_scene_file_falls_back_to_a_new_call(self):
        pl = self.prefetched()
        self.scene.unlink()
        self.build(pl)
        self.assertEqual(len(self.calls), 1)


class PrefetchImagesTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.paused = self.enter(mock.patch.object(gemini_web, "paused", return_value=0))
        self.enter(mock.patch.object(cli, "ai_daily_left", return_value=50))
        self.built = []

        def build(pl, out, cfg, **kw):
            self.built.append(pl["product"]["product_id"])
            if self.ok:
                pl.update(image_source="gemini", scene_path="/tmp/s.png", style="k0")
            else:
                pl.update(image_source="fallback")
            return str(out)
        self.ok = True
        self.enter(mock.patch.object(cli, "build_image", side_effect=build))

    def enter(self, patcher):
        mock_obj = patcher.start()
        self.addCleanup(patcher.stop)
        return mock_obj

    def add(self, pid, status="pending", **extra):
        pl = payload(**extra)
        pl["product"]["product_id"] = pid
        did = db.add_draft(self.conn, "dm", pid, pl)
        db.set_status(self.conn, did, status)
        return did

    def pl(self, did):
        return json.loads(self.conn.execute("SELECT payload FROM drafts WHERE id = ?", (did,)).fetchone()["payload"])

    def test_one_draft_per_run_oldest_first_and_stored(self):
        a, b = self.add("a"), self.add("b")
        self.assertEqual(cli.prefetch_images(CFG, self.conn), a)
        self.assertEqual(self.built, ["a"])
        stored = self.pl(a)["prefetch"]
        self.assertEqual((stored["style"], stored["scene_path"]), ("k0", "/tmp/s.png"))
        self.assertEqual(cli.prefetch_images(CFG, self.conn), b)  # a is done, next run takes b
        self.assertEqual(self.built, ["a", "b"])

    def test_failure_stores_nothing_but_counts_a_try_and_waits_before_retrying(self):
        a = self.add("a")
        self.ok = False
        self.assertEqual(cli.prefetch_images(CFG, self.conn), a)
        pl = self.pl(a)
        self.assertNotIn("prefetch", pl)
        self.assertEqual(pl["prefetch_tries"], 1)
        self.assertIsNone(cli.prefetch_images(CFG, self.conn))  # too soon

    def test_tries_are_limited(self):
        a = self.add("a", prefetch_tries=2)
        self.assertIsNone(cli.prefetch_images(CFG, self.conn))
        self.assertEqual(self.built, [])
        self.assertNotIn("prefetch", self.pl(a))

    def test_skips_when_paused_when_a_caption_is_approved_or_without_a_gemini_backend(self):
        self.add("a")
        self.paused.return_value = 600
        self.assertIsNone(cli.prefetch_images(CFG, self.conn))
        self.paused.return_value = 0
        approved = self.add("x", status="approved")
        self.assertIsNone(cli.prefetch_images(CFG, self.conn))
        db.set_status(self.conn, approved, "ready")
        self.assertIsNone(cli.prefetch_images({"image": {"enabled": True, "backend": "openrouter"}}, self.conn))
        self.assertEqual(self.built, [])

    def test_draft_without_a_product_photo_is_skipped(self):
        did = self.add("a")
        pl = self.pl(did)
        pl["product"]["image_url"] = ""
        db.set_payload(self.conn, did, pl)
        self.assertIsNone(cli.prefetch_images(CFG, self.conn))


class AutoRetryTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        patchers = [mock.patch.object(gemini_web, "paused", return_value=0),
                    mock.patch.object(cli, "ai_daily_left", return_value=50),
                    mock.patch.object(cli, "ai_tries_left", return_value=2)]
        self.paused = patchers[0].start()
        self.tries = patchers[2].start()
        patchers[1].start()
        self.addCleanup(mock.patch.stopall)

    def card(self, source="fallback", mid="m1", **extra):
        did = db.add_draft(self.conn, "dm", "1", payload(image_source=source, image_message_id=mid, **extra))
        db.set_status(self.conn, did, "image_pending")
        buttons.register(self.conn, mid, did, buttons.IMAGE, edits_left=2)
        return did

    def note(self, mid):
        return (buttons.state(self.conn, mid) or {}).get("note")

    def test_queues_one_retry_for_a_fallback_card(self):
        a = self.card(mid="m1")
        b = self.card(mid="m2")
        self.assertEqual(cli.auto_retry_fallbacks(CFG, self.conn), a)
        self.assertEqual(self.note("m1")["kind"], "retry")
        self.assertIsNone(self.note("m2"))
        pl = json.loads(self.conn.execute("SELECT payload FROM drafts WHERE id = ?", (a,)).fetchone()["payload"])
        self.assertEqual(pl["auto_retries"], 1)
        self.assertEqual(cli.auto_retry_fallbacks(CFG, self.conn), b)  # a is waiting 20 minutes, b is next
        self.assertIsNone(cli.auto_retry_fallbacks(CFG, self.conn))

    def test_good_cards_paused_gemini_and_used_up_tries_are_left_alone(self):
        self.card(source="gemini", mid="m1")
        self.assertIsNone(cli.auto_retry_fallbacks(CFG, self.conn))
        self.card(mid="m2")
        self.paused.return_value = 300
        self.assertIsNone(cli.auto_retry_fallbacks(CFG, self.conn))
        self.paused.return_value = 0
        self.tries.return_value = 0
        self.assertIsNone(cli.auto_retry_fallbacks(CFG, self.conn))
        self.assertIsNone(self.note("m2"))

    def test_limit_per_card(self):
        self.card(mid="m1", auto_retries=2)
        self.assertIsNone(cli.auto_retry_fallbacks(CFG, self.conn))

    def test_old_drafts_and_cards_with_an_unhandled_note_are_skipped(self):
        old = self.card(mid="m1")
        self.conn.execute("UPDATE drafts SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (old,))
        self.conn.commit()
        self.assertIsNone(cli.auto_retry_fallbacks(CFG, self.conn))
        self.card(mid="m2")
        st = buttons.state(self.conn, "m2")
        st["note"] = {"id": 1, "kind": "edit", "text": "brighter"}
        buttons._save(self.conn, "m2", st)
        self.assertIsNone(cli.auto_retry_fallbacks(CFG, self.conn))
