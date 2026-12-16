"""Make one image on gemini.google.com in real Chrome, with the owner's signed-in Gemini account.

Alternative to the paid OpenRouter image model ([image] backend = "gemini_web" in config.toml).
Playwright drives Google Chrome (channel="chrome", visible window) with its own profile in
~/.babebasket/gemini-profile. The owner signs in there once, by hand:

    python3 -m babebasket gemini-login     # plain Chrome on that profile; sign in, then Cmd+Q

Every image is a new Gemini chat in "Create image" mode at 3:4; the first image Gemini returns
is taken, downloaded with page.expect_download() straight into memory (never via ~/Downloads).

Safety: a sign-in page, captcha or "unusual traffic" stops the backend. A marker file is
written and the owner is told on Discord once; until `gemini-login` is run again, every call
returns None at once (so the pipeline uses the plain background). At most `daily_cap` images
a day (default 30), with a random 5-10 s gap between images, counted across runs.
"""

from __future__ import annotations

import base64
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

HOME = Path.home() / ".babebasket"
PROFILE = HOME / "gemini-profile"
COUNTER = HOME / "gemini-daily-count.json"
STOPPED = HOME / "gemini-stopped"
URL = "https://gemini.google.com/app"
IMAGES_URL = "https://gemini.google.com/image"   # the Images page (2026-12-10): its own composer, ratio and format
CHROME = "/Applications/Google Chrome.app"


class GeminiStop(RuntimeError):
    """Sign-in page, captcha or abuse warning: stop and tell the owner."""


class GeminiCap(RuntimeError):
    """Daily image cap reached."""


class ImageRefused(RuntimeError):
    """Gemini answered in words that it cannot draw now (tool unavailable / no tool calls left)."""

    soft = False   # True: only THIS request failed ("encountered an error"); the tool itself still works


class ImageError(ImageRefused):
    soft = True


REFUSAL = re.compile(r"tool (?:call )?(?:limit|is currently unavailable|isn.t available|wasn.t available|"
                     r"call is unavailable)|tool calls? remaining|maximum number of tool calls|"
                     r"(?:cannot|can.?t|unable to|couldn.?t|wasn.?t able to|not able to) (?:generate|create|make) "
                     r"(?:the |an |this |that |any )?images?", re.I)
# Gemini's "something went wrong with THIS request": the tool works, a shorter prompt often goes through
# (2026-12-10: #319 and #322 failed with the full rules block, the same pack with the scene alone drew in 60 s).
SOFT_ERROR = re.compile(r"encountered an error doing what you asked|(?:seem to be )?encountering an error|"
                        r"hard time fulfilling your request|something else instead", re.I)


def _cfg(cfg: dict) -> dict:
    g = (cfg.get("image") or {}).get("gemini_web") or {}
    return {"ratio": g.get("ratio", "3:4"), "timeout": int(g.get("timeout", 180)),
            "daily_cap": int(g.get("daily_cap", 30)), "min_gap": float(g.get("min_gap", 5)),
            "mode": g.get("mode", "images"), "pause_minutes": float(g.get("refusal_pause_minutes", 120)),
            "max_gap": float(g.get("max_gap", 10))}


# ---------- daily counter and stop marker ----------

def _count() -> dict:
    try:
        data = json.loads(COUNTER.read_text())
    except (OSError, ValueError):
        data = {}
    if data.get("date") != date.today().isoformat():  # a new day resets the count, not a pause or a refusal streak
        data = {"date": date.today().isoformat(), "count": 0, "last": data.get("last", 0),
                "pause_until": data.get("pause_until", 0), "refused": data.get("refused", 0)}
    return data


def _save_count(data: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    tmp = COUNTER.with_name(COUNTER.name + ".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, COUNTER)


REFUSALS_BEFORE_PAUSE = 2
last_refused = False   # the last generate_image() call ended in a refusal (the caller does not count that try)
last_soft = False      # ... and it was only a per-request error: the caller may try again with a shorter prompt


def paused() -> float:
    """Seconds left of the pause after repeated refusals (0 = not paused)."""
    return max(0.0, float(_count().get("pause_until", 0)) - time.time())


def stopped() -> str | None:
    try:
        return STOPPED.read_text().strip() or "stopped"
    except OSError:
        return None


def _stop(reason: str) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    first = not STOPPED.exists()
    STOPPED.write_text(f"{time.strftime('%F %T')} {reason}\n")
    if first:
        _tell_owner(reason)


def _tell_owner(reason: str) -> None:
    try:
        from babebasket import config, discord

        channel = config.load()["discord"]["channel_id"]
        discord._call("POST", f"/channels/{channel}/messages", {
            "content": f"⚠️ Gemini (Chrome) đã dừng: {reason}\nẢnh mới tạm dùng nền trơn. "
                       "Kiểm tra trên Mac mini, rồi chạy `python3 -m babebasket gemini-login` để bật lại.",
            "allowed_mentions": {"parse": []}})
    except Exception as err:  # Discord down must not hide the stop
        print(f"gemini_web: could not notify Discord: {err}", file=sys.stderr)


# ---------- sign-in (done by the owner) ----------

def login() -> None:
    """Open plain Chrome (no automation) on the bot profile so the owner signs in by hand."""
    PROFILE.mkdir(parents=True, exist_ok=True)
    STOPPED.unlink(missing_ok=True)
    subprocess.run(["open", "-na", CHROME, "--args", f"--user-data-dir={PROFILE}",
                    "--no-first-run", "--no-default-browser-check", URL], check=True)
    print(f"Chrome is open on {PROFILE}.\n"
          "Sign in to Gemini there, check that 'Create image' is offered, then quit that Chrome with Cmd+Q.")


# ---------- one image ----------

def _check_page(page) -> None:
    if "accounts.google.com" in page.url:
        raise GeminiStop("Gemini asked to sign in (accounts.google.com)")
    if "/sorry/" in page.url or page.locator("iframe[src*='recaptcha']").count():
        raise GeminiStop("captcha")
    body = (page.locator("body").inner_text(timeout=5000) or "").lower()
    if "unusual traffic" in body or "ungewöhnlichen datenverkehr" in body:
        raise GeminiStop("Google reports unusual traffic")
    if page.locator("a[aria-label^='Sign in'], a[href*='ServiceLogin']").count():
        raise GeminiStop("signed out of Gemini")


def _suffix(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


DOWNLOAD = 'model-response button[aria-label="Download full-sized image"]'
DOWNLOAD_SELECTORS = (
    DOWNLOAD,
    'model-response button[aria-label*="download" i]',
    'model-response button[aria-label*="herunterladen" i]',
    'model-response button[aria-label*="tải xuống" i]',
    'model-response [role="button"][aria-label*="download" i]',
    'model-response [role="button"][aria-label*="herunterladen" i]',
    'model-response [role="button"][aria-label*="tải xuống" i]',
    'model-response a[download]',
)
MIN_IMAGE_WIDTH = 512
MIN_IMAGE_BYTES = 10_000


def _uploaded_image_srcs(page) -> set[str]:
    """Snapshot blob: URLs of uploaded reference thumbnails before sending the prompt."""
    try:
        srcs = page.evaluate(
            "() => Array.from(document.querySelectorAll('img[src^=\"blob:\"]'))"
            ".map(im => im.currentSrc || im.getAttribute('src') || '').filter(Boolean)"
        )
        return set(srcs or ())
    except Exception:
        return set()


def _find_download_button(page, selector: str = DOWNLOAD):
    """Return the first matching download button locator inside model-response, or None."""
    selectors = (selector,) + tuple(s for s in DOWNLOAD_SELECTORS if s != selector) if selector else DOWNLOAD_SELECTORS
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                return loc.last
        except Exception:
            continue
    return None


def _find_generated_image(page, exclude_srcs: set[str] | None = None,
                          min_width: int = MIN_IMAGE_WIDTH) -> dict | None:
    """Find a completed large <img> inside model-response (never an uploaded reference thumbnail)."""
    excluded = list(exclude_srcs or ())
    try:
        return page.evaluate(
            """([excluded, minWidth]) => {
                const skip = new Set(excluded);
                const imgs = Array.from(document.querySelectorAll('model-response img'));
                for (let i = imgs.length - 1; i >= 0; i--) {
                    const im = imgs[i];
                    const src = im.currentSrc || im.getAttribute('src') || '';
                    if (!src || skip.has(src) || src.startsWith('data:image/svg')) continue;
                    if (im.complete && im.naturalWidth >= minWidth) {
                        return {index: i, src, width: im.naturalWidth, height: im.naturalHeight};
                    }
                }
                return null;
            }""",
            [excluded, min_width],
        )
    except Exception:
        return None


def _decode_data_url(url: str) -> bytes | None:
    if not url or not url.startswith("data:image/") or ";base64," not in url:
        return None
    try:
        return base64.b64decode(url.split(";base64,", 1)[1])
    except Exception:
        return None


def _fetch_image_bytes(page, img: dict, ms: int) -> bytes:
    """Read a generated <img>'s bytes via data URL, in-page blob fetch, context.request, or canvas."""
    src = img.get("src") or ""
    data = _decode_data_url(src)
    if data and len(data) >= MIN_IMAGE_BYTES:
        return data

    # blob: URLs live in the page origin (Gemini 2026-12-16 renders full-res blob:https://gemini.google.com/...)
    if src.startswith("blob:"):
        try:
            b64 = page.evaluate(
                """async (url) => {
                    const res = await fetch(url);
                    if (!res.ok) return null;
                    const buf = new Uint8Array(await res.arrayBuffer());
                    let s = '';
                    for (let i = 0; i < buf.length; i += 0x8000) {
                        s += String.fromCharCode(...buf.subarray(i, i + 0x8000));
                    }
                    return btoa(s);
                }""",
                src,
            )
            if b64:
                data = base64.b64decode(b64)
                if len(data) >= MIN_IMAGE_BYTES:
                    return data
        except Exception:
            pass

    # Authenticated HTTP(S) image URLs (e.g. lh3.googleusercontent.com)
    if src.startswith(("http://", "https://")):
        try:
            resp = page.context.request.get(src, timeout=ms)
            if resp.ok:
                data = resp.body()
                if len(data) >= MIN_IMAGE_BYTES:
                    return data
        except Exception:
            pass

    # Last resort: draw the <img> onto an offscreen canvas in the page
    try:
        data_url = page.evaluate(
            """(idx) => {
                const im = document.querySelectorAll('model-response img')[idx];
                if (!im || !im.naturalWidth) return null;
                const c = document.createElement('canvas');
                c.width = im.naturalWidth;
                c.height = im.naturalHeight;
                c.getContext('2d').drawImage(im, 0, 0);
                return c.toDataURL('image/png');
            }""",
            img.get("index", 0),
        )
        data = _decode_data_url(data_url or "")
        if data and len(data) >= MIN_IMAGE_BYTES:
            return data
    except Exception:
        pass

    raise RuntimeError(f"could not read generated image bytes from {src[:80]!r}")


def _download_via_button(page, download_btn, ms: int, tmp: str, img_index: int | None = None) -> bytes:
    """Hover the generated image and click the download button, saving into tmp."""
    # Verified 2026-11-22: clicking as soon as the button is attached does nothing; wait,
    # hover the image, then a normal click. Gemini fetches the full-size file through a few
    # redirects first, so the download event can take 30+ s.
    download_btn.wait_for(state="visible", timeout=30_000)
    page.wait_for_timeout(3000)
    imgs = page.locator("model-response img")
    if imgs.count():
        target = imgs.nth(img_index) if img_index is not None else imgs.last
        try:
            target.hover()
            page.wait_for_timeout(800)
        except Exception:
            pass
    with page.expect_download(timeout=ms) as dl:
        download_btn.click()
    out = Path(tmp) / "result"
    dl.value.save_as(out)
    data = out.read_bytes()
    if len(data) < MIN_IMAGE_BYTES:
        raise RuntimeError(f"download is only {len(data)} bytes")
    return data


def _wait_for_image(page, timeout: int, ms: int, tmp: str, selector: str = DOWNLOAD,
                    exclude_srcs: set[str] | None = None) -> bytes:
    """Wait for a finished generated image (download button or large <img> in model-response) and return its bytes."""
    deadline = time.time() + timeout
    while True:
        download_btn = _find_download_button(page, selector)
        if download_btn is not None:
            try:
                return _download_via_button(page, download_btn, ms, tmp)
            except Exception as err:
                img = _find_generated_image(page, exclude_srcs=exclude_srcs)
                if img is not None:
                    return _fetch_image_bytes(page, img, ms)
                raise err

        img = _find_generated_image(page, exclude_srcs=exclude_srcs)
        if img is not None:
            # Give Gemini a moment to finish settling and check if hovering reveals a download control.
            page.wait_for_timeout(1500)
            try:
                page.locator("model-response img").nth(img["index"]).hover()
                page.wait_for_timeout(800)
            except Exception:
                pass
            download_btn = _find_download_button(page, selector)
            if download_btn is not None:
                try:
                    return _download_via_button(page, download_btn, ms, tmp, img_index=img["index"])
                except Exception:
                    pass
            latest = _find_generated_image(page, exclude_srcs=exclude_srcs) or img
            return _fetch_image_bytes(page, latest, ms)

        _check_page(page)
        try:
            text = page.locator("model-response").last.inner_text(timeout=3000) \
                if page.locator("model-response").count() else ""
        except Exception:  # the answer is still being drawn into the page: look again on the next poll
            text = ""
        if REFUSAL.search(text):  # Gemini already said it cannot: waiting longer only wastes time
            raise ImageRefused(f"Gemini refused: {text[:200]!r}")
        if SOFT_ERROR.search(text):
            raise ImageError(f"Gemini errored on this request: {text[:200]!r}")
        if time.time() > deadline:
            raise RuntimeError(f"no image after {timeout}s: {text[:200]!r}")
        page.wait_for_timeout(2000)


def _images_page(page, files: list[str], prompt: str, ratio: str, timeout: int, ms: int, tmp: str) -> bytes:
    """Gemini's Images page (since 2026-12-10 the only place that still draws: the chat's "Create image" tool
    answered "0 tool calls remaining"). Upload, ratio, prompt, send, download."""
    page.goto(IMAGES_URL, wait_until="domcontentloaded")
    page.wait_for_timeout(2500)
    _check_page(page)
    page.locator('[aria-label="Enter a prompt for Gemini"]').wait_for(state="visible")
    page.locator('input[type="file"][accept^="image"]').first.set_input_files(files)
    page.wait_for_function(
        "n => document.querySelectorAll('img[src^=\"blob:\"]').length >= n", arg=len(files), timeout=60_000)
    if ratio:
        page.get_by_role("button", name=re.compile(r"Aspect ratio", re.I)).first.click()
        page.get_by_role("menuitemradio", name=ratio).first.click()
    box = page.locator('[aria-label="Enter a prompt for Gemini"]')
    box.click()
    box.fill(prompt)
    uploaded = _uploaded_image_srcs(page)
    page.locator('button[aria-label="Send message"]').click()
    return _wait_for_image(page, timeout, ms, tmp, DOWNLOAD, exclude_srcs=uploaded)


def _run(images: list[bytes], prompt: str, ratio: str, timeout: int, mode: str = "images") -> bytes:
    from playwright.sync_api import sync_playwright

    if not (PROFILE / "Default").exists():
        raise GeminiStop("no Chrome profile yet: run `python3 -m babebasket gemini-login` and sign in")
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_CLIENT"):
        # Seen 2026-11-22: Chrome started over SSH cannot read the login keychain, finds its
        # cookies unreadable and drops the Google sign-in for good. Only run in the GUI session.
        raise RuntimeError("running over SSH: Chrome must be started from the logged-in GUI session")
    in_use = subprocess.run(["pgrep", "-f", f"user-data-dir={PROFILE}"], capture_output=True).stdout.strip()
    if in_use:
        raise RuntimeError(f"Chrome is still open on {PROFILE}: quit it (Cmd+Q) and try again")
    ms = timeout * 1000
    with tempfile.TemporaryDirectory(prefix="babebasket-gemini-") as tmp, sync_playwright() as pw:
        files = []
        for i, img in enumerate(images):
            p = Path(tmp) / f"input{i}{_suffix(img)}"
            p.write_bytes(img)
            files.append(str(p))
        ctx = pw.chromium.launch_persistent_context(
            str(PROFILE), channel="chrome", headless=False, accept_downloads=True,
            downloads_path=tmp, viewport={"width": 1280, "height": 900},
            # The owner signed in with plain Chrome, whose cookies are locked with the real
            # macOS keychain: Playwright's mock keychain would make the profile look signed out.
            ignore_default_args=["--use-mock-keychain", "--enable-automation"],
            args=["--disable-blink-features=AutomationControlled", "--no-first-run"])
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(30_000)
            if mode == "images":
                return _images_page(page, files, prompt, ratio, timeout, ms, tmp)
            page.goto(URL, wait_until="domcontentloaded")  # /app = a new chat every time
            page.wait_for_timeout(2500)
            _check_page(page)

            tools = page.locator('button[aria-label="Upload and tools"]')
            tools.wait_for(state="visible")
            tools.click()
            # Verified 2026-11-22: gem-menu-item, role menuitemcheckbox for the tools.
            page.locator("gem-menu-item").filter(has_text=re.compile(r"^\s*Create image\s*$")).first.click()
            page.locator('button[aria-label="Deselect Images"]').wait_for(state="visible")

            tools.click()
            with page.expect_file_chooser() as chooser:
                page.locator("gem-menu-item").filter(has_text="Upload files").first.click()
            chooser.value.set_files(files)
            page.wait_for_function(
                "n => document.querySelectorAll('img[src^=\"blob:\"]').length >= n", arg=len(files),
                timeout=60_000)

            if ratio:
                page.get_by_role("button", name=re.compile(r"Aspect ratio", re.I)).first.click()
                page.get_by_role("menuitemradio", name=ratio).first.click()

            box = page.locator('[aria-label="Enter a prompt for Gemini"]')
            box.click()
            box.fill(prompt)
            uploaded = _uploaded_image_srcs(page)
            page.locator('button[aria-label="Send message"]').click()

            return _wait_for_image(page, timeout, ms, tmp, DOWNLOAD, exclude_srcs=uploaded)
        finally:
            ctx.close()


def generate_image(images: list[bytes], prompt: str, cfg: dict) -> bytes | None:
    """One Gemini web image from the attached images + prompt. None on any failure."""
    global last_refused, last_soft
    last_refused = last_soft = False
    g = _cfg(cfg)
    reason = stopped()
    if reason:
        print(f"gemini_web: stopped ({reason}); run `python3 -m babebasket gemini-login`", file=sys.stderr)
        return None
    left = paused()
    if left:  # Gemini refused twice in a row: asking again at once only fails again (and costs 1-3 minutes)
        last_refused = True
        print(f"gemini_web: paused for {int(left // 60)} more minutes (Gemini refused to draw)", file=sys.stderr)
        return None
    count = _count()
    if count["count"] >= g["daily_cap"]:
        print(f"gemini_web: daily cap of {g['daily_cap']} images reached", file=sys.stderr)
        return None
    wait = random.uniform(g["min_gap"], g["max_gap"]) - (time.time() - count.get("last", 0))
    if wait > 0:
        time.sleep(wait)
    count["count"] += 1  # counted before the attempt: a failed try still used Gemini
    count["last"] = time.time()
    _save_count(count)
    try:
        data = _run(images, prompt, g["ratio"], g["timeout"], g["mode"])
        count = _count()
        count["refused"] = 0
        _save_count(count)
        return data
    except ImageRefused as err:
        # Gemini said in words it cannot draw (tool unavailable / no tool calls left): nothing was drawn, so
        # the try does not count against the day or the post, and two in a row pause the backend for a while.
        last_refused = True
        last_soft = err.soft
        count = _count()
        count["count"] = max(0, count["count"] - 1)
        if not err.soft:  # a per-request error says nothing about the tool, so it never starts a pause
            count["refused"] = count.get("refused", 0) + 1
        if count.get("refused", 0) >= REFUSALS_BEFORE_PAUSE:
            count["pause_until"] = time.time() + g["pause_minutes"] * 60
            count["refused"] = 0
        _save_count(count)
        print(f"gemini_web: refused: {str(err)[:200]}", file=sys.stderr)
    except GeminiStop as err:
        _stop(str(err))
        print(f"gemini_web: STOP: {err}", file=sys.stderr)
    except Exception as err:
        print(f"gemini_web: failed: {type(err).__name__}: {str(err)[:300]}", file=sys.stderr)
    finally:
        count = _count()
        count["last"] = time.time()
        _save_count(count)
    return None
