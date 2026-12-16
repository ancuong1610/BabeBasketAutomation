import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from babebasket import gemini_web, scene

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
PRODUCT = {"brand": "Mixa", "name": "Urea Cica Repair+, 400 ml"}
CFG = {"image": {"enabled": True, "backend": "gemini_web", "gemini_web": {"min_gap": 0, "max_gap": 0}}}


class GeminiWebTest(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(gemini_web, n, tmp / f) for n, f in
                        (("HOME", "."), ("COUNTER", "count.json"), ("STOPPED", "stopped"))]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def test_scene_uses_gemini_web_with_3_4_prompt(self):
        with mock.patch.object(gemini_web, "_run", return_value=b"IMG") as run:
            out = scene.generate(PNG, PRODUCT, CFG, post=lambda *a, **k: self.fail("no OpenRouter call"))
        self.assertEqual(out, b"IMG")
        images, prompt, ratio, _, mode = run.call_args.args
        self.assertEqual(mode, "images")
        self.assertEqual(images, [PNG])
        self.assertIn("Mixa", prompt)
        self.assertIn("3:4", prompt)
        self.assertNotIn("4:5", prompt)
        self.assertEqual(ratio, "3:4")

    def test_edit_sends_previous_then_packshot(self):
        with mock.patch.object(gemini_web, "_run", return_value=b"IMG") as run:
            scene.generate(PNG, PRODUCT, CFG, feedback="brighter", previous=b"OLD")
        self.assertEqual(run.call_args.args[0], [b"OLD", PNG])

    def test_k4_uses_real_evidence_as_second_input_or_third_for_edits(self):
        evidence = b"shop texture"
        for kwargs, expected, position in (({}, [PNG, evidence], "SECOND"),
                                           ({"feedback": "brighter", "previous": b"OLD"},
                                            [b"OLD", PNG, evidence], "THIRD")):
            with self.subTest(position=position), mock.patch.object(gemini_web, "generate_image") as gen:
                scene.generate(PNG, PRODUCT, CFG, style="k4", evidence=evidence, **kwargs)
                images, text, _ = gen.call_args.args
                self.assertEqual(images, expected)
                self.assertIn(f"The {position} attached image is a real photo", text)
                self.assertIn("copy its colour, shade, thickness, finish and texture exactly", text)

    def test_daily_cap(self):
        cfg = {"image": {**CFG["image"], "gemini_web": {"min_gap": 0, "max_gap": 0, "daily_cap": 2}}}
        with mock.patch.object(gemini_web, "_run", return_value=b"IMG") as run:
            results = [scene.generate(PNG, PRODUCT, cfg) for _ in range(3)]
        self.assertEqual(results, [b"IMG", b"IMG", None])
        self.assertEqual(run.call_count, 2)

    def test_stop_marks_and_blocks_next_calls(self):
        with mock.patch.object(gemini_web, "_run", side_effect=gemini_web.GeminiStop("captcha")) as run, \
                mock.patch.object(gemini_web, "_tell_owner") as tell:
            self.assertIsNone(scene.generate(PNG, PRODUCT, CFG))
            self.assertIsNone(scene.generate(PNG, PRODUCT, CFG))
        self.assertEqual(run.call_count, 1)
        tell.assert_called_once()
        self.assertIn("captcha", gemini_web.stopped())

    def test_failure_returns_none(self):
        with mock.patch.object(gemini_web, "_run", side_effect=TimeoutError("selector")):
            self.assertIsNone(scene.generate(PNG, PRODUCT, CFG))


class SshGuardTest(unittest.TestCase):
    def test_never_launches_chrome_over_ssh(self):
        with mock.patch.dict("os.environ", {"SSH_CONNECTION": "1.2.3.4 1 5.6.7.8 22"}), \
                mock.patch("playwright.sync_api.sync_playwright") as pw:
            with self.assertRaisesRegex(RuntimeError, "SSH"):
                gemini_web._run([PNG], "p", "3:4", 10)
        pw.assert_not_called()


class StyleTest(unittest.TestCase):
    def _prompt(self, style=None, product=PRODUCT, image_cfg=None, **kwargs):
        cfg = {"image": {"enabled": True, "backend": "gemini_web", **(image_cfg or {})}}
        with mock.patch.object(gemini_web, "generate_image", return_value=b"IMG") as gen:
            scene.generate(PNG, product, cfg, style=style, **kwargs)
        return gen.call_args.args[1]

    def test_k1_is_a_flat_lay_without_hands(self):
        text = self._prompt("k1")
        self.assertIn("flat lay", text)
        self.assertIn("No hands", text)
        self.assertIn("70-80% of the image height", text)
        self.assertNotIn("22%", text)
        self.assertIn("Mixa", text)

    def test_k1_hints_at_the_scent_subtly(self):
        text = self._prompt("k1", scent=["fresh orange and mandarin slices", "vanilla pods and vanilla flowers"])
        self.assertIn("smells of", text)
        self.assertIn("smells of, placed", text)
        self.assertIn(": fresh orange and mandarin slices. Make it clearly recognisable", text)
        self.assertIn("Next to it, smaller: vanilla pods and vanilla flowers.", text)
        self.assertIn("never cover or touch the label", text)
        self.assertIn("ASYMMETRICALLY", text)
        self.assertNotIn("smells of", self._prompt("k1"))

    def test_k1_set_up_differs_between_products_but_not_for_one(self):
        setups = {scene.k1_props({"product_id": str(i)}) for i in range(40)}
        self.assertGreaterEqual(len(setups), 6)
        self.assertEqual(scene.k1_props({"product_id": "7"}), scene.k1_props({"product_id": "7"}))
        self.assertEqual(scene.k1_props({"product_id": "8", "mood_seed": "7"}), scene.k1_props({"product_id": "7"}))

    def test_k0_stays_the_default_hand_in_aisle(self):
        text = self._prompt()
        self.assertIn("aisle", text)
        self.assertIn("top 20%", text)
        self.assertIn("NO yellow, orange or warm cast", text)
        self.assertIn("natural skin texture", text)

    def test_k3_is_a_close_up_hand_and_gradient_with_true_scale(self):
        text = self._prompt("k3")
        self.assertIn("hand holding", text)
        self.assertIn("gradient studio background", text)
        self.assertIn("the product holds 400 ml", text)

    def test_k4_without_evidence_shows_only_the_product(self):
        text = self._prompt("k4")
        self.assertIn("light marble or pastel surface", text)
        self.assertIn("Show only the product with no swatch", text)
        self.assertIn("only the CLOSED packaging", text)

    def test_other_styles_forbid_showing_contents_even_when_evidence_is_available(self):
        for style in ("k0", "k1", "k3"):
            for kwargs in ({}, {"feedback": "open the jar", "previous": b"OLD"}):
                with self.subTest(style=style, edit=bool(kwargs)):
                    text = self._prompt(style, evidence=b"shop texture", **kwargs)
                    self.assertIn("only the CLOSED packaging", text)
                    self.assertIn("Never show the product opened, applied, dripping or swatched", text)

    def test_all_styles_keep_packaging_rules_and_only_k0_reserves_text_space(self):
        for style in scene.STYLES:
            with self.subTest(style=style):
                text = self._prompt(style)
                self.assertEqual("top 20%" in text, style == "k0")
                self.assertIn("Exactly as many items", text)
                self.assertIn("same shape, colours, brand, logo and label text", text)
                self.assertIn("not cropped", text)
                self.assertIn("Do not add any text", text)
                self.assertIn("vertical 3:4 photo", text)

    def test_pair_notes_preserve_both_bottles_and_relative_sizes(self):
        pair = {**PRODUCT, "pair": {"name": "Conditioner"}}
        for style, note in {"k0": "two hands of the same woman", "k1": "lying next to each other",
                            "k3": "two hands of the same woman", "k4": "closed bottles side by side"}.items():
            with self.subTest(style=style):
                text = self._prompt(style, pair)
                self.assertIn(note, text)
                self.assertIn("Two bottles, not one", text)
                self.assertIn("true relative sizes", text)

    def test_edit_only_reserves_text_space_for_k0(self):
        for style in scene.STYLES:
            with self.subTest(style=style):
                text = self._prompt(style, feedback="brighter", previous=b"OLD")
                self.assertEqual("top 20%" in text, style == "k0")
                self.assertIn('"brighter"', text)

    def test_style_falls_back_through_config_and_unknowns_use_k0(self):
        self.assertIn("flat lay", self._prompt(image_cfg={"style": "k1"}))
        cfg = {"default_style": "k3", "style": "k1"}
        self.assertIn("gradient", self._prompt(image_cfg=cfg))
        self.assertIn("swatch", self._prompt("k4", image_cfg=cfg))
        self.assertIn("aisle", self._prompt("k2", image_cfg=cfg))


class RefusalTest(unittest.TestCase):
    """2026-12-10: Gemini answered "0 tool calls remaining"; waiting 300 s for nothing cost 5 minutes a try."""

    def setUp(self):
        import tempfile

        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(gemini_web, "HOME", self.tmp),
                        mock.patch.object(gemini_web, "COUNTER", self.tmp / "count.json"),
                        mock.patch.object(gemini_web, "STOPPED", self.tmp / "stopped"),
                        mock.patch.object(gemini_web.time, "sleep")]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.cfg = {"image": {"gemini_web": {"min_gap": 0, "max_gap": 0}}}

    def test_refusal_words_are_recognised(self):
        for text in ("I cannot generate the image right now because the image generation tool is currently unavailable.",
                     "the image generation tool isn't available in this session (0 tool calls remaining).",
                     "the tool call limit for this request was reached",
                     ):
            self.assertTrue(gemini_web.REFUSAL.search(text), text)
        for text in ("I'm having a hard time fulfilling your request. Can I help you with something else instead?",
                     "I encountered an error doing what you asked. Could you try again?",
                     "I seem to be encountering an error. Can I try something else for you?"):
            self.assertTrue(gemini_web.SOFT_ERROR.search(text), text)
            self.assertFalse(gemini_web.REFUSAL.search(text), text)
        self.assertFalse(gemini_web.REFUSAL.search("Creating your image with Nano Banana"))

    def test_a_refusal_is_not_counted_and_two_pause_the_backend(self):
        with mock.patch.object(gemini_web, "_run", side_effect=gemini_web.ImageRefused("no tool")) as run:
            self.assertIsNone(gemini_web.generate_image([PNG], "p", self.cfg))
            self.assertTrue(gemini_web.last_refused)
            self.assertEqual(gemini_web._count()["count"], 0)
            self.assertIsNone(gemini_web.generate_image([PNG], "p", self.cfg))
            self.assertGreater(gemini_web.paused(), 3600)
            self.assertIsNone(gemini_web.generate_image([PNG], "p", self.cfg))   # paused: Gemini not asked
            self.assertEqual(run.call_count, 2)
            self.assertTrue(gemini_web.last_refused)

    def test_a_per_request_error_never_starts_a_pause_and_is_marked_soft(self):
        with mock.patch.object(gemini_web, "_run", side_effect=gemini_web.ImageError("errored")):
            for _ in range(3):
                self.assertIsNone(gemini_web.generate_image([PNG], "p", self.cfg))
        self.assertTrue(gemini_web.last_soft)
        self.assertEqual(gemini_web.paused(), 0)
        self.assertEqual(gemini_web._count()["count"], 0)

    def test_scene_steps_down_after_soft_errors_facts_then_short_rules(self):
        sent = []

        def fake(images, text, cfg):
            sent.append(text)
            gemini_web.last_soft = len(sent) < 3
            return None if len(sent) < 3 else b"IMG"
        cfg = {"image": {"backend": "gemini_web", "gemini_web": {}}}
        product = {"brand": "Rexona", "name": "Deocreme, 60 ml"}
        with mock.patch.object(gemini_web, "generate_image", fake):
            self.assertEqual(scene.generate(PNG, product, cfg, style="k1", facts="- product 1: a stick"), b"IMG")
        self.assertEqual(len(sent), 3)
        self.assertIn("Packaging facts", sent[0])
        self.assertIn("Hard rules", sent[1])
        self.assertNotIn("Packaging facts", sent[1])
        self.assertNotIn("Hard rules", sent[2])
        self.assertIn("exactly like the attached image", sent[2])

    def test_the_short_step_keeps_the_pair_note_and_does_not_forbid_hands_in_a_hand_scene(self):
        sent = []

        def fake(images, text, cfg):
            sent.append(text)
            gemini_web.last_soft = True
            return None
        cfg = {"image": {"backend": "gemini_web", "gemini_web": {}}}
        product = {"brand": "OGX", "name": "Shampoo", "pair": {"name": "Conditioner"}}
        with mock.patch.object(gemini_web, "generate_image", fake):
            scene.generate(PNG, product, cfg, style="k0")
        self.assertEqual(len(sent), 2)
        self.assertIn("TWO products", sent[0])
        self.assertIn("TWO products", sent[1])
        self.assertNotIn("No hands, no people", sent[1])

    def test_no_short_step_for_an_edit_or_a_swatch_photo(self):
        sent = []

        def fake(images, text, cfg):
            sent.append(text)
            gemini_web.last_soft = True
            return None
        cfg = {"image": {"backend": "gemini_web", "gemini_web": {}}}
        with mock.patch.object(gemini_web, "generate_image", fake):
            scene.generate(PNG, {"brand": "x", "name": "y"}, cfg, style="k1", feedback="to hơn", previous=PNG)
        self.assertEqual(len(sent), 1)

    def test_scene_does_not_step_down_after_a_hard_refusal_or_success(self):
        sent = []

        def fake(images, text, cfg):
            sent.append(text)
            gemini_web.last_soft = False
            return None
        cfg = {"image": {"backend": "gemini_web", "gemini_web": {}}}
        with mock.patch.object(gemini_web, "generate_image", fake):
            self.assertIsNone(scene.generate(PNG, {"brand": "x", "name": "y"}, cfg, style="k1", facts="f"))
        self.assertEqual(len(sent), 1)

    def test_a_good_image_resets_the_refusals(self):
        with mock.patch.object(gemini_web, "_run", side_effect=gemini_web.ImageRefused("no tool")):
            gemini_web.generate_image([PNG], "p", self.cfg)
        with mock.patch.object(gemini_web, "_run", return_value=b"IMG"):
            self.assertEqual(gemini_web.generate_image([PNG], "p", self.cfg), b"IMG")
        self.assertEqual(gemini_web._count()["refused"], 0)
        self.assertEqual(gemini_web._count()["count"], 1)

    def test_more_refusal_wordings(self):
        for text in ("I can't generate that image right now", "I'm unable to generate an image", "I cannot generate images"):
            self.assertTrue(gemini_web.REFUSAL.search(text), text)

    def test_the_pause_and_the_refusal_streak_survive_midnight(self):
        gemini_web._save_count({"date": "2000-01-01", "count": 9, "last": 1, "pause_until": time.time() + 7200, "refused": 1})
        data = gemini_web._count()
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["refused"], 1)
        self.assertGreater(gemini_web.paused(), 3600)

    def test_a_plain_failure_still_counts(self):
        with mock.patch.object(gemini_web, "_run", side_effect=TimeoutError("selector")):
            gemini_web.generate_image([PNG], "p", self.cfg)
        self.assertFalse(gemini_web.last_refused)
        self.assertEqual(gemini_web._count()["count"], 1)


BIG_PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 12_000


class _FakeLocator:
    def __init__(self, count=0, text="", on_click=None, on_hover=None):
        self._count = count
        self._text = text
        self._on_click = on_click
        self._on_hover = on_hover

    def count(self):
        return self._count

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self

    def nth(self, _idx):
        return self

    def wait_for(self, **_kwargs):
        return None

    def hover(self):
        if self._on_hover:
            self._on_hover()

    def click(self):
        if self._on_click:
            self._on_click()

    def inner_text(self, **_kwargs):
        return self._text


class _FakeDownloadCtx:
    def __init__(self, data: bytes):
        self._data = data
        self.value = self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def save_as(self, path):
        Path(path).write_bytes(self._data)


class _FakeRequestResp:
    def __init__(self, ok: bool, data: bytes = b""):
        self.ok = ok
        self._data = data

    def body(self):
        return self._data


class _FakePage:
    def __init__(self, locators=None, evaluate_fn=None, download_data=BIG_PNG,
                 request_get=None, url="https://gemini.google.com/image"):
        self.url = url
        self._locators = locators or {}
        self._evaluate_fn = evaluate_fn
        self._download_data = download_data
        self.waits = []
        self.context = mock.Mock()
        self.context.request.get = request_get or (lambda _url, **_kw: _FakeRequestResp(False))

    def locator(self, selector: str):
        val = self._locators.get(selector)
        if callable(val):
            return val()
        return val if val is not None else _FakeLocator(0)

    def wait_for_timeout(self, ms: int):
        self.waits.append(ms)

    def evaluate(self, script, arg=None):
        if self._evaluate_fn:
            return self._evaluate_fn(script, arg)
        return None

    def expect_download(self, **_kwargs):
        if isinstance(self._download_data, Exception):
            raise self._download_data
        return _FakeDownloadCtx(self._download_data)


class WaitForImageTest(unittest.TestCase):
    def test_find_download_button_tries_localized_selectors(self):
        for sel in (
            gemini_web.DOWNLOAD,
            'model-response button[aria-label*="herunterladen" i]',
            'model-response button[aria-label*="tải xuống" i]',
            'model-response a[download]',
        ):
            with self.subTest(selector=sel):
                btn = _FakeLocator(1)
                page = _FakePage(locators={sel: btn})
                self.assertIs(gemini_web._find_download_button(page), btn)
        self.assertIsNone(gemini_web._find_download_button(_FakePage()))

    def test_fetch_image_bytes_from_blob_http_canvas_and_data_url(self):
        import base64

        b64 = base64.b64encode(BIG_PNG).decode("ascii")
        # 1) data URL
        data_img = {"index": 0, "src": f"data:image/png;base64,{b64}"}
        self.assertEqual(gemini_web._fetch_image_bytes(_FakePage(), data_img, 5000), BIG_PNG)

        # 2) blob: URL via in-page fetch
        blob_page = _FakePage(evaluate_fn=lambda script, arg: b64 if "fetch(url)" in script else None)
        blob_img = {"index": 0, "src": "blob:https://gemini.google.com/abc"}
        self.assertEqual(gemini_web._fetch_image_bytes(blob_page, blob_img, 5000), BIG_PNG)

        # 3) https:// URL via authenticated page.context.request
        http_page = _FakePage(request_get=lambda url, **_kw: _FakeRequestResp(True, BIG_PNG))
        http_img = {"index": 0, "src": "https://lh3.googleusercontent.com/gen-img"}
        self.assertEqual(gemini_web._fetch_image_bytes(http_page, http_img, 5000), BIG_PNG)

        # 4) canvas fallback when context.request fails
        canvas_page = _FakePage(
            request_get=lambda url, **_kw: _FakeRequestResp(False),
            evaluate_fn=lambda script, arg: f"data:image/png;base64,{b64}" if "toDataURL" in script else None,
        )
        self.assertEqual(gemini_web._fetch_image_bytes(canvas_page, http_img, 5000), BIG_PNG)

        # 5) rejects tiny payloads
        tiny_page = _FakePage(request_get=lambda url, **_kw: _FakeRequestResp(True, b"tiny"))
        with self.assertRaises(RuntimeError):
            gemini_web._fetch_image_bytes(tiny_page, http_img, 5000)

    def test_wait_for_image_downloads_via_localized_button(self):
        tmp = tempfile.mkdtemp()
        btn = _FakeLocator(1)
        page = _FakePage(locators={
            'model-response button[aria-label*="herunterladen" i]': btn,
            "model-response img": _FakeLocator(1),
        })
        out = gemini_web._wait_for_image(page, timeout=5, ms=5000, tmp=tmp)
        self.assertEqual(out, BIG_PNG)

    def test_wait_for_image_reads_generated_blob_img_when_no_download_button(self):
        import base64

        tmp = tempfile.mkdtemp()
        b64 = base64.b64encode(BIG_PNG).decode("ascii")
        uploaded = "blob:https://gemini.google.com/uploaded-ref"
        generated = "blob:https://gemini.google.com/generated-result"

        def eval_fn(script, arg):
            if "naturalWidth" in script:
                excluded, min_w = arg
                # Ensure uploaded reference src is excluded and only the new generated image is returned
                self.assertIn(uploaded, excluded)
                self.assertGreaterEqual(min_w, 512)
                return {"index": 0, "src": generated, "width": 1752, "height": 2336}
            if "fetch(url)" in script:
                self.assertEqual(arg, generated)
                return b64
            return None

        page = _FakePage(locators={"model-response img": _FakeLocator(1)}, evaluate_fn=eval_fn)
        out = gemini_web._wait_for_image(page, timeout=5, ms=5000, tmp=tmp, exclude_srcs={uploaded})
        self.assertEqual(out, BIG_PNG)

    def test_wait_for_image_uses_download_button_revealed_on_hover(self):
        tmp = tempfile.mkdtemp()
        state = {"hovered": False}

        def on_hover():
            state["hovered"] = True

        page = _FakePage(
            locators={
                "model-response img": _FakeLocator(1, on_hover=on_hover),
                gemini_web.DOWNLOAD: lambda: _FakeLocator(1 if state["hovered"] else 0),
            },
            evaluate_fn=lambda script, arg: {"index": 0, "src": "https://lh3.googleusercontent.com/x",
                                             "width": 1024, "height": 1365} if "naturalWidth" in script else None,
        )
        out = gemini_web._wait_for_image(page, timeout=5, ms=5000, tmp=tmp)
        self.assertTrue(state["hovered"])
        self.assertEqual(out, BIG_PNG)

    def test_wait_for_image_falls_back_to_img_bytes_if_download_click_fails(self):
        tmp = tempfile.mkdtemp()
        page = _FakePage(
            locators={
                gemini_web.DOWNLOAD: _FakeLocator(1),
                "model-response img": _FakeLocator(1),
            },
            download_data=TimeoutError("download never started"),
            request_get=lambda url, **_kw: _FakeRequestResp(True, BIG_PNG),
            evaluate_fn=lambda script, arg: {"index": 0, "src": "https://lh3.googleusercontent.com/x",
                                             "width": 1024, "height": 1365} if "naturalWidth" in script else None,
        )
        out = gemini_web._wait_for_image(page, timeout=5, ms=5000, tmp=tmp)
        self.assertEqual(out, BIG_PNG)

    def test_wait_for_image_keeps_refusal_soft_error_and_timeout(self):
        tmp = tempfile.mkdtemp()
        refusal_page = _FakePage(locators={
            "model-response": _FakeLocator(1, text="I cannot generate images right now."),
            "body": _FakeLocator(1, text=""),
        })
        with self.assertRaises(gemini_web.ImageRefused):
            gemini_web._wait_for_image(refusal_page, timeout=5, ms=5000, tmp=tmp)

        soft_page = _FakePage(locators={
            "model-response": _FakeLocator(1, text="I encountered an error doing what you asked."),
            "body": _FakeLocator(1, text=""),
        })
        with self.assertRaises(gemini_web.ImageError):
            gemini_web._wait_for_image(soft_page, timeout=5, ms=5000, tmp=tmp)

        timeout_page = _FakePage(locators={
            "model-response": _FakeLocator(1, text="Creating your image with Nano Banana 3"),
            "body": _FakeLocator(1, text=""),
        })
        with self.assertRaisesRegex(RuntimeError, "no image after 0s"):
            gemini_web._wait_for_image(timeout_page, timeout=0, ms=5000, tmp=tmp)


if __name__ == "__main__":
    unittest.main()
