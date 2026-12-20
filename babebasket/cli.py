"""babe basket pipeline commands.

    python3 -m babebasket scrape            # dm (+ Rossmann categories in config) -> SQLite + CSV
    python3 -m babebasket shortlist         # show today's picks
    python3 -m babebasket draft             # details + reviews + LLM drafts for the shortlist
    python3 -m babebasket post              # send drafted cards to Discord
    python3 -m babebasket check             # read caption + image approvals, make images, publish ready posts
    python3 -m babebasket publish           # publish approved drafts to enabled platforms
    python3 -m babebasket forum-setup       # status tags + guide text on the review forum (once)
    python3 -m babebasket queue             # approved posts waiting to be published, with their slots
    python3 -m babebasket daily             # scrape + draft + post
    python3 -m babebasket try dm 3050111    # one product end to end, printed (no Discord)
    python3 -m babebasket try dm 3050111 --image   # ... and render the post image
    python3 -m babebasket try rossmann first --image  # first product of a saved Rossmann page
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import fcntl
import json
import os
import re
import sys
import time
from functools import partial
from pathlib import Path

from babebasket import buttons, config, db, llm, pricing, repost, scene, schedule, shortlist, usage, wishes
from babebasket.config import DATA
from babebasket.stores import dm, rossmann


def dm_categories(cfg: dict) -> list[str]:
    """dm categories to scrape: every group's list (plus a legacy [dm] categories list), no repeats."""
    names = [c for g in cfg.get("groups", {}).values() for c in g.get("dm", [])]
    names += cfg.get("dm", {}).get("categories", [])
    return list(dict.fromkeys(names))


def cmd_scrape(cfg: dict, conn, stores: tuple[str, ...] = ("dm", "rossmann")) -> None:
    all_rows = []
    for category in dm_categories(cfg) if "dm" in stores else []:
        rows = dm.crawl_category(category)
        print(f"dm  {category}: {len(rows)} products")
        if not rows:
            print(f"    ! no products: is '{category}' an exact dm category name?", file=sys.stderr)
        all_rows += rows
        time.sleep(dm.DELAY_SECONDS)
    offer_rows = []
    for url in cfg.get("rossmann", {}).get("offer_pages", []) if "rossmann" in stores else []:
        try:  # weekly flyer / online offers: discounts become ranking boosts (coupons table)
            found = rossmann.crawl_category(url)
        except Exception as err:
            print(f"rossmann offers {url}: failed: {err}", file=sys.stderr)
            continue
        print(f"rossmann offers {url}: {len(found)} products, {sum(1 for r in found if r.get('offer_pct'))} discounted")
        offer_rows += found
        all_rows += found
    if offer_rows:
        from babebasket import coupons
        print(f"rossmann offers: {coupons.replace_store_offers(conn, offer_rows)} discounts saved")
    for url in cfg.get("rossmann", {}).get("categories", []) if "rossmann" in stores else []:
        try:
            rows = rossmann.crawl_category(url)
        except Exception as err:
            print(f"rossmann {url}: failed: {err}", file=sys.stderr)
            continue
        print(f"rossmann {url}: {len(rows)} products")
        all_rows += rows

    unique = {(r["store"], r["product_id"]): r for r in all_rows}
    db.upsert_products(conn, list(unique.values()))
    path = DATA / f"products_{dt.date.today().isoformat()}.csv"
    with path.open("w", newline="", encoding="utf-8") as fh:
        dm.write_csv(unique.values(), fh)
    print(f"{len(unique)} products -> {path}")


def cmd_shortlist(cfg: dict, conn) -> list[dict]:
    picks = shortlist.pick(conn, cfg)
    for p in picks:
        q = pricing.quote(p["price_eur"], p["store"], cfg)
        print(f"{p['score']:6.2f}  {p['group']:5} {p['store']:8} {p['brand'][:20]:20} €{p['price_eur']:<6}  "
              + (f"NEW (brand {p.get('brand_rating', 0):.2f}★)" if p.get("is_new") else f"{p['rating']:.2f}★ {p['review_count']:>5}")
              + f"  {p['name'][:50]}")
    return picks


def enrich(product: dict) -> tuple[dict, list[dict]]:
    if product["store"] == "dm":
        detail = dm.fetch_detail(product["product_id"])
        time.sleep(1)
        reviews = dm.fetch_reviews(product["product_id"])
        if detail.get("images"):
            product["image_url"] = detail["images"][0]
        if detail.get("gallery"):
            product["gallery"] = clean_gallery(detail["gallery"])
        return detail, reviews
    return {"claims": [], "breadcrumbs": [], "description": ""}, []


MAX_GALLERY = 8
SAME_PHOTO_BITS = 5  # dHash distance at or below which two photos count as the same


def clean_gallery(items: list[dict], fetch=None) -> list[str]:
    """The product page's photos without repeats: same link, near-identical picture, or photos dm marks as AI-made.

    Only the small thumbnails are downloaded for the comparison. Order is kept (first = store packshot).
    """
    from babebasket import postimage

    fetch = fetch or fetch_bytes
    kept, hashes, seen = [], [], set()
    for item in items:
        url = item.get("url")
        if not url or url in seen or item.get("ai"):
            continue
        seen.add(url)
        try:
            h = postimage.dhash(fetch(item.get("thumb") or url))
        except Exception:  # thumbnail not readable: keep the photo, it just is not compared
            h = None
        if h is not None and any(bin(h ^ o).count("1") <= SAME_PHOTO_BITS for o in hashes):
            continue
        if h is not None:
            hashes.append(h)
        kept.append(url)
        if len(kept) >= MAX_GALLERY:
            break
    return kept


def make_draft(product: dict, cfg: dict) -> dict:
    detail, reviews = enrich(product)
    pair, pair_detail, price = product.get("pair"), None, product["price_eur"]
    if pair:  # shampoo + matching conditioner, sold together
        time.sleep(1)
        pair_detail, pair_reviews = enrich(pair)
        reviews = reviews[:8] + pair_reviews[:6]
        price = round(price + (pair.get("price_eur") or 0), 2)
    coupon = product.get("coupon") or {}
    weight = pricing.estimate_weight(product["name"])[0] + (pricing.estimate_weight(pair["name"])[0] if pair else 0)
    quote = pricing.quote(price, product["store"], cfg, None if coupon.get("in_price") else coupon.get("percent"),
                          weight_g=weight)
    quote["weight_estimated"] = True
    variant_details = []
    for variant in product.get("variants") or []:  # other scents / hair types of the line, one post
        variant_details.append(variant_detail(variant))
    variants = list(zip(product.get("variants") or [], variant_details))
    draft = llm.draft_post(product, detail, reviews, cfg, pair=pair, pair_detail=pair_detail, variants=variants or None)
    warnings = llm.warnings(draft, had_reviews=bool(reviews))
    out = {"product": product, "detail": detail, "quote": quote, "draft": draft, "warnings": warnings}
    if variant_details:
        out["variant_details"] = variant_details
    return out


def variant_detail(variant: dict) -> dict:
    """Shop text and the big packshot of one variant; {} if the shop cannot be asked (the draft still goes)."""
    if variant.get("store") != "dm":
        return {}
    try:
        time.sleep(1)
        detail = dm.fetch_detail(variant["product_id"])
    except Exception as err:
        print(f"! detail for variant {variant.get('product_id')}: {err}", file=sys.stderr)
        return {}
    if detail.get("images"):
        variant["image_url"] = detail["images"][0]
    return detail


def fetch_bytes(url: str) -> bytes:
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (babebasket)"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


MAX_POST_PHOTOS = 10


def photo_plan(payload: dict, cfg: dict) -> dict:
    """Return the first configured rule matching any of the product's attributes."""
    product = payload["product"]
    if product.get("pair"):
        return {"rule": "pair", "kinds": [], "max_photos": 1}
    if product.get("variants"):  # the other pages are the variants' own images
        return {"rule": "variants", "kinds": [], "max_photos": 1}
    categories = set((product.get("categories") or "").split("; "))
    llm_kind = ((payload.get("draft") or {}).get("labels") or {}).get("kind")
    for rule in cfg.get("photos", {}).get("rule", []):
        pattern = rule.get("name_regex")
        if (not any(key in rule for key in ("name_regex", "groups", "categories", "llm_kinds"))
                or (pattern and re.search(pattern, product.get("name") or "", re.I))
                or product.get("group") in rule.get("groups", [])
                or categories.intersection(rule.get("categories", []))
                or llm_kind in rule.get("llm_kinds", [])):
            return {"rule": rule["name"], "kinds": rule.get("kinds", []), "max_photos": rule.get("max_photos", 1)}
    return {"rule": "default", "kinds": [], "max_photos": 1}


def classified_gallery(product: dict, cfg: dict, classify=None) -> list[dict]:
    try:
        if len(product.get("gallery") or []) > 1:
            return (classify or scene.classify_gallery)(product, cfg, fetch_bytes)
    except (Exception, SystemExit) as err:
        print(f"! gallery classification for {product.get('product_id')}: {err}", file=sys.stderr)
    return []


def plan_photos(payload: dict, cfg: dict, classify=None, *, gallery: list[dict] | None = None) -> tuple[list[str], dict]:
    """Choose supporting photos and collect confirmed contents references from the same classification."""
    product = payload["product"]
    plan = photo_plan(payload, cfg)
    evidence = {"texture": None, "swatch": None}
    if gallery is None:
        gallery = classified_gallery(product, cfg, classify)
    packshot = product.get("source_original") or product.get("image_url")
    by_kind = {"packshot": [packshot]} if packshot else {}
    has_shade = product.get("group") == "makeup" or scene.shade_of(product.get("name", ""))
    for photo in gallery:
        url, kind, shade = photo["url"], photo["type"], photo.get("this_shade")
        if shade is True:
            if kind == "texture" and evidence["texture"] is None:
                evidence["texture"] = url
            if kind in ("lip_swatch", "skin_swatch") and evidence["swatch"] is None:
                evidence["swatch"] = url
        if kind in scene.SHADE_PHOTO_TYPES and (shade is False or (has_shade and shade is not True)):
            continue
        if kind != "packshot":
            by_kind.setdefault(kind, []).append(url)
    urls = list(dict.fromkeys(url for kind in plan["kinds"] for url in by_kind.get(kind, [])))
    limit = max(0, min(plan["max_photos"], MAX_POST_PHOTOS) - 1)
    return urls[:limit], evidence


def labels_for(payload: dict) -> dict:
    """The words on the post image: the draft's labels, or the owner's own text sent with 🔤."""
    labels = llm.image_labels(payload["draft"])
    return {**labels, **payload.get("labels_override", {})}


def labels_from_reply(text: str, current: dict) -> dict:
    """🔤 reply: first line is the title, the next lines (up to 3) the points; one line changes only the title."""
    lines = [re.sub(r"^\s*[•▫️\-–—*·]+\s*", "", l).strip() for l in re.split(r"\n| / ", text)]
    lines = [l for l in lines if l]
    if not lines:
        return {}
    out = {"title": lines[0][:80]}
    if len(lines) > 1:
        out["points"] = [l[:80] for l in lines[1:4]]
    return out


def can_reletter(payload: dict) -> bool:
    # Image cards made before style selection always had text.
    return scene.has_text(scene.resolve_style({}, payload.get("style")))


def reletter(payload: dict, out, fetch_bytes=None) -> str | None:
    """Put the (new) words on the image's existing scene again. Free: no AI call."""
    if not can_reletter(payload):
        return None

    from PIL import Image

    from babebasket import postimage

    scene_path = payload.get("scene_path")
    if scene_path and Path(scene_path).exists():
        base = Image.open(scene_path)
    else:  # plain-background image: rebuild it from the packshot
        fetch = fetch_bytes or globals()["fetch_bytes"]
        product = payload["product"]
        packshot = fetch(product["image_url"])
        if (product.get("pair") or {}).get("image_url"):
            packshot = postimage.side_by_side(packshot, fetch(product["pair"]["image_url"]))
        base = postimage.fallback_scene(packshot)
    path = postimage.save(postimage.render(base, labels_for(payload)), out)
    payload["image_path"] = str(path)
    return str(path)


def build_image(payload: dict, out, cfg: dict, fetch_bytes=fetch_bytes, gen=None, ai: bool = True,
                feedback: str = "", previous: bytes | None = None, describe=None, check=None) -> str | None:
    """Render the post image for a draft payload. Returns the file path, or None if there is no packshot.

    With ai=True: Gemini scene first; if it fails or returns something that is not an image,
    the plain fallback background is used. With ai=False: plain background only (free).
    `feedback` (+ the `previous` AI scene) asks the model to fix that scene instead of starting over.
    Sets payload["image_path"], payload["image_source"] and, for AI images, payload["scene_path"]
    (the scene without text, kept so a later fix can edit it).
    """
    import io

    from PIL import Image, UnidentifiedImageError

    from babebasket import postimage

    if gen is None:  # the real image model: also read the packaging first and check the result after
        gen, describe, check = scene.generate, describe or scene.describe_packaging, check or scene.check_fidelity
    product = payload["product"]
    if not product.get("image_url"):
        return None
    try:
        packshot = fetch_bytes(product["image_url"])
        pair = product.get("pair") or {}
        if pair.get("image_url"):  # shampoo + conditioner: both bottles in one picture
            packshot = postimage.side_by_side(packshot, fetch_bytes(pair["image_url"]))
    except Exception as err:
        print(f"! packshot download failed for {product['product_id']}: {err}", file=sys.stderr)
        return None
    style = scene.resolve_style(cfg.get("image", {}), payload.get("style"))
    evidence = None
    payload.pop("image_note", None)
    prefetch = payload.get("prefetch")
    use_prefetch = (ai and not feedback and payload.get("image_versions", 0) == 0
                    and isinstance(prefetch, dict) and prefetch.get("style") == style
                    and bool(prefetch.get("scene_path")) and Path(prefetch["scene_path"]).exists())
    if feedback or payload.get("image_versions", 0) > 0:
        payload.pop("prefetch", None)
    if ai and style == "k4" and not use_prefetch:
        refs = payload.get("evidence") or {}
        for kind in ("texture", "swatch"):
            if url := refs.get(kind):
                try:
                    evidence = fetch_bytes(url)
                except Exception as err:
                    print(f"! {kind} evidence download failed for {product.get('product_id')}: {err}", file=sys.stderr)
                if evidence:
                    break
        if not evidence:
            payload["image_note"] = ("🫧 Shop không có ảnh chất thật của sản phẩm này, nên ảnh không vẽ chất kem "
                                     "(không để AI tự bịa).")
    source, base = "fallback", None
    facts = ""
    payload.pop("fidelity", None)
    if use_prefetch:
        facts = prefetch.get("facts", "")
        if facts:
            payload["packaging_facts"] = facts
        generated = Path(prefetch["scene_path"]).read_bytes()
        if generated:
            try:
                base = Image.open(io.BytesIO(generated))
                base.load()
                source = "gemini"
                if prefetch.get("fidelity") is not None:
                    payload["fidelity"] = prefetch["fidelity"]
            except (UnidentifiedImageError, OSError) as err:
                print(f"! scene was not an image for {product['product_id']}: {err}", file=sys.stderr)
                base = None
    else:
        if ai and describe:  # e.g. "opaque iridescent pink bottle": stops the model inventing clear plastic
            facts = payload.get("packaging_facts") or describe(packshot, cfg)
            payload["packaging_facts"] = facts
        scent = scene.scent_props(product, payload.get("detail")) if ai and style == "k1" else []
        extra = {k: v for k, v in (("feedback", feedback), ("previous", previous), ("facts", facts),
                                   ("evidence", evidence), ("scent", scent)) if v}
        generated = gen(packshot, product, cfg, style=style, **extra) if ai else None
        if generated:
            try:
                base = Image.open(io.BytesIO(generated))
                base.load()
                source = "gemini"
                if check:
                    payload["fidelity"] = check(packshot, generated, cfg, facts=facts, style=style, evidence=evidence)
            except (UnidentifiedImageError, OSError) as err:
                print(f"! scene was not an image for {product['product_id']}: {err}", file=sys.stderr)
                base = None
    if base is None:
        base = postimage.fallback_scene(packshot)
    if source == "gemini":
        scene_path = Path(out).with_name(Path(out).stem + "-scene.png")
        scene_path.parent.mkdir(parents=True, exist_ok=True)
        base.save(scene_path, "PNG")
        payload["scene_path"] = str(scene_path)
    if source == "fallback" or scene.has_text(style):
        image = postimage.render(base, labels_for(payload))
    else:
        image = postimage.render_clean(base)
    path = postimage.save(image, out)
    payload["style"] = style
    payload["image_path"], payload["image_source"] = str(path), source
    return str(path)


def cmd_draft(cfg: dict, conn, limit: int | None) -> None:
    for product in shortlist.pick(conn, cfg, limit):
        try:
            payload = make_draft(product, cfg)
        except Exception as err:
            usage.flush(conn, None)
            print(f"! {product['brand']} {product['name'][:40]}: {err}", file=sys.stderr)
            continue
        # No image yet: the post image is made only after the caption is approved (see cmd_images).
        draft_id = db.add_draft(conn, product["store"], product["product_id"], payload)
        usage.flush(conn, draft_id)
        tokens = payload["draft"].get("_usage", {})
        print(f"draft #{draft_id}: {product['brand']} · {product['name'][:50]}  "
              f"({tokens.get('total_tokens', '?')} tokens)")


def berlin_midnight_utc() -> str:
    """Start of today in Berlin, as the UTC timestamp format drafts.created_at uses."""
    from zoneinfo import ZoneInfo

    local = dt.datetime.now(ZoneInfo("Europe/Berlin")).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def daily_running(locks=None) -> bool:
    """True while a `daily` run (scrape, draft, post) holds its run.sh lock with a live process."""
    pid_file = (locks or DATA / "locks") / "daily.lock" / "pid"
    try:
        pid = int(pid_file.read_text().strip())
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def cmd_refill(cfg: dict, conn) -> list[int]:
    """Keep today's list at [shortlist] per_day: every ❌ (caption or image) gets a replacement draft.

    Only once today's daily run has drafted something; the same group is refilled first.
    At most [shortlist] refill_max_per_day replacements a day (each costs one caption call).
    Returns the new draft ids; their cards go out with the next `post`.
    """
    sc = cfg["shortlist"]
    if daily_running():  # 2026-11-23: refilling while `daily` was still drafting doubled the day's drafts
        return []
    rows = conn.execute("SELECT id, status, payload FROM drafts WHERE created_at >= ?",
                        (berlin_midnight_utc(),)).fetchall()
    if not rows:
        return []
    payloads = [json.loads(r["payload"]) for r in rows]
    # Drafts the owner asked for herself (🔎 wishes) or chose to repost (🔁) are extra: they neither fill nor free a daily slot.
    daily = [(r, p) for r, p in zip(rows, payloads) if not p.get("wish") and not p.get("repost_of")]
    if not daily:
        return []
    live = [p for r, p in daily if r["status"] != "rejected"]
    rejected = sum(1 for r, _ in daily if r["status"] == "rejected")
    refills_done = sum(1 for p in payloads if p.get("refill"))
    # Only a ❌ earns a replacement: a day that is simply not fully drafted yet is not refilled.
    missing = min(rejected - refills_done, sc["per_day"] - len(live), sc.get("refill_max_per_day", 10) - refills_done)
    if missing <= 0:
        return []
    groups = cfg.get("groups") or shortlist.DEFAULT_GROUPS
    short = {g: rules.get("per_day", 0) - sum(1 for p in live if p["product"].get("group") == g)
             for g, rules in groups.items()}
    order = [g for g, n in sorted(short.items(), key=lambda kv: -kv[1]) for _ in range(max(0, n))]
    # Rejected ones too: never offered again today (but their line and type stay free for a replacement).
    today = [dict(p["product"], _rejected=r["status"] == "rejected") for r, p in zip(rows, payloads)]
    new_ids = []
    while missing > 0:
        group = order.pop(0) if order else ""
        picks = shortlist.pick(conn, cfg, limit=1, only_group=group, today=today)
        if not picks:
            print("refill: no more products to offer today", file=sys.stderr)
            break
        product = picks[0]
        today.append(product)
        try:
            payload = make_draft(product, cfg)
        except Exception as err:
            usage.flush(conn, None)
            print(f"! refill {product['brand']} {product['name'][:40]}: {err}", file=sys.stderr)
            continue
        payload["refill"] = True
        draft_id = db.add_draft(conn, product["store"], product["product_id"], payload)
        usage.flush(conn, draft_id)
        new_ids.append(draft_id)
        missing -= 1
        print(f"draft #{draft_id}: refill ({product.get('group')}) {product['brand']} · {product['name'][:50]}")
    return new_ids


NOTICE_TTL = 120  # seconds a short notice (ack, hint) stays before `check` deletes it; 0 = keep ([discord] notice_ttl_seconds)


def forum_id(cfg: dict) -> str:
    """The review forum ([discord] forum_channel_id): each new draft becomes a post there. Empty = approval channel."""
    return str(cfg.get("discord", {}).get("forum_channel_id") or "")


def use_buttons(cfg: dict, payload: dict | None = None) -> bool:
    """Button cards need the forum and the button bot (`bot`, LaunchAgent com.babebasket.bot)."""
    if not (cfg["discord"].get("buttons") and forum_id(cfg)):
        return False
    return payload is None or bool(payload.get("forum"))


def card_channel(cfg: dict, payload: dict) -> str:
    """Where the caption card lives: the draft's own forum post, or the approval channel."""
    if payload.get("forum") and payload.get("thread_id"):
        return payload["thread_id"]
    return cfg["discord"]["channel_id"]


def brief(conn, channel: str, message_id: str, text: str) -> str:
    """A reply that says something once (ack, hint) and is deleted after NOTICE_TTL, so it does not bury the cards."""
    from babebasket import discord

    sent = discord.reply(channel, message_id, text)
    if NOTICE_TTL > 0 and sent:
        delete_at = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=NOTICE_TTL)).isoformat(timespec="seconds")
        conn.execute("INSERT INTO notices (channel, message_id, delete_at) VALUES (?, ?, ?)",
                     (str(channel), str(sent), delete_at))
        conn.commit()
    return sent


def sweep_notices(conn, now: str | None = None) -> int:
    """Delete short notices whose time is up. A notice that is already gone counts as deleted."""
    from babebasket import discord

    now = now or db.now()
    done = 0
    for row in conn.execute("SELECT rowid, channel, message_id FROM notices WHERE delete_at <= ? LIMIT 20",
                            (now,)).fetchall():
        try:
            discord.delete_message(row["channel"], row["message_id"])
        except Exception as err:
            # 404: already gone. 50083: its thread was archived, the notice can no longer be deleted: give up
            if "404" not in str(err) and "50083" not in str(err):
                print(f"! notice {row['message_id']} not deleted: {err}", file=sys.stderr)
                continue
        conn.execute("DELETE FROM notices WHERE rowid = ?", (row["rowid"],))
        done += 1
    conn.commit()
    return done


def sync_forum(cfg: dict, conn) -> None:
    """Keep each forum post's tag in step with its draft status.

    Posts the reviewer has nothing left to do on (in the queue, or finished) are archived, so the open list is
    only what still needs a tap. A later bot message (publish confirmation) reopens a post; the next status
    change archives it again.
    """
    from babebasket import discord

    forum = forum_id(cfg)
    if not forum:
        return
    rows = conn.execute(
        "SELECT id, status, payload FROM drafts WHERE json_extract(payload, '$.forum') = 1 "
        "AND status != coalesce(json_extract(payload, '$.forum_tag'), '') ORDER BY id").fetchall()
    for row in rows:
        payload = json.loads(row["payload"])
        status = row["status"]
        if status in ("drafted", "posting"):
            continue
        archive = status in discord.ARCHIVED
        if archive and conn.execute("SELECT 1 FROM notices WHERE channel = ? LIMIT 1",
                                    (payload["thread_id"],)).fetchone():
            continue  # an archived post's notices can no longer be deleted: archive once they are swept
        try:
            discord.set_post_tag(payload["thread_id"], discord.forum_tag_id(forum, status), final=archive)
        except Exception as err:
            print(f"! forum tag for draft #{row['id']}: {err}", file=sys.stderr)
            continue
        payload["forum_tag"] = status
        db.set_payload(conn, row["id"], payload)


def dashboard_text(conn, now: dt.datetime | None = None, extra: str = "") -> str:
    now = now or dt.datetime.now(dt.timezone.utc)
    count = {s: n for s, n in conn.execute("SELECT status, COUNT(*) FROM drafts GROUP BY status")}
    since = dt.datetime.combine(now.astimezone(schedule.TZ).date(), dt.time(0), schedule.TZ)
    published = [r for r in conn.execute("SELECT payload FROM drafts WHERE status = 'published'")
                 if any((p.get("published_at") or "") >= since.astimezone(dt.timezone.utc).isoformat()
                        for p in (json.loads(r["payload"]).get("posted") or {}).values())]
    lines = ["📊 **Tổng quan**",
             f"🕐 Chờ duyệt caption: **{count.get('pending', 0)}**",
             f"🖼️ Chờ ảnh / chờ duyệt ảnh: **{count.get('approved', 0) + count.get('image_pending', 0)}**",
             f"📦 Trong kho: **{count.get('ready', 0)}**"]
    for row in sorted(db.drafts(conn, "ready"), key=lambda r: json.loads(r["payload"]).get("publish_at") or ""):
        payload = json.loads(row["payload"])
        slot = payload.get("publish_at")
        when = schedule.local_label(dt.datetime.fromisoformat(slot)) if slot else "ngay"
        name = f"{payload['product'].get('brand', '')} {payload['product'].get('name', '')}".strip()[:50]
        link = f"<#{payload['thread_id']}>" if payload.get("thread_id") else f"#{row['id']}"
        lines.append(f"  • {when} · {link} {name}")
    lines.append(f"✅ Đã đăng hôm nay: **{len(published)}**")
    if count.get("publish_failed"):
        lines.append(f"⚠️ Lỗi đăng: **{count['publish_failed']}**")
    body = "\n".join(lines)
    return (body[:2000 - len(extra) - 2] + "\n\n" + extra) if extra else body[:2000]


def forum_shortcuts(overview_post: str | None, wish_thread: str | None) -> str:
    links = [f"{label} <#{thread}>" for label, thread in
             (("📊 Tổng quan", overview_post), ("🔎 Yêu cầu sản phẩm", wish_thread)) if thread]
    return ("🔗 Lối tắt: " + " · ".join(links)) if links else ""


def update_dashboard(cfg: dict, conn) -> None:
    """One pinned 📊 post in the forum, edited in place only when its content or buttons change."""
    from babebasket import coupons, discord

    forum = forum_id(cfg)
    if not forum:
        return
    section = repost.dashboard_lines(conn)
    text = dashboard_text(conn, extra=section)
    components = wishes.ask_components() + repost.dashboard_rows(conn)
    # Include components in the cached state so an existing overview post gets the button on the next check.
    wish_thread = cfg["discord"].get("wish_thread_id")
    post = coupons._kv(conn, "dashboard_post")
    shortcuts = forum_shortcuts(post, wish_thread)
    state = json.dumps({"text": text, "components": components, "shortcuts": shortcuts}, ensure_ascii=False)
    if post and coupons._kv(conn, "dashboard_text") == state:
        return
    try:
        if post:
            discord._call("PATCH", f"/channels/{post}/messages/{post}",
                          {"content": text, "components": components})
        else:
            post = discord.create_post(forum, "📊 Tổng quan",
                                       {"content": text, "components": components,
                                        "allowed_mentions": {"parse": []}})
            coupons._kv(conn, "dashboard_post", post)
            try:
                discord._call("PATCH", f"/channels/{post}", {"flags": 2})  # pin it to the top (needs Manage Threads)
            except Exception as err:
                print(f"! pin dashboard: {err}", file=sys.stderr)
        shortcuts = forum_shortcuts(post, wish_thread)
        try:  # a forum pins one post only: the second entry point is a link in the forum's guide text
            discord.set_forum_shortcuts(forum, shortcuts)
        except Exception as err:
            print(f"! forum shortcuts: {err}", file=sys.stderr)
        coupons._kv(conn, "dashboard_text", json.dumps({"text": text, "components": components,
                                                        "shortcuts": shortcuts}, ensure_ascii=False))
    except Exception as err:
        print(f"! dashboard: {err}", file=sys.stderr)


def announce_new_posts(channel: str, forum: str, posts: list[tuple[int, dict, str]]) -> None:
    """With the forum on, the approval channel is the notification feed: one line per batch of new posts.

    Turn on phone notifications for that channel only; the forum itself can stay muted.
    """
    from babebasket import discord

    lines = [f"🕐 **{len(posts)} bài mới chờ duyệt** trong <#{forum}>:"]
    lines += [f"• <#{thread}> {product.get('brand', '')} {product.get('name', '')}".rstrip()[:120]
              for _, product, thread in posts]
    try:
        discord._send(channel, {"content": "\n".join(lines)[:2000], "allowed_mentions": {"parse": []}})
    except Exception as err:
        print(f"! new posts notice: {err}", file=sys.stderr)


def cmd_post(cfg: dict, conn) -> None:
    from babebasket import discord

    channel = cfg["discord"]["channel_id"]
    if not channel:
        raise SystemExit("Set discord.channel_id in config.toml or DISCORD_CHANNEL_ID in .env")
    failed, new_posts = [], []
    for row in db.drafts(conn, "drafted"):
        # Claim the draft first: `daily` and `check` (refill) can post at the same time, and only the run whose
        # UPDATE changes the row sends its card (2026-11-23: unclaimed drafts got two cards each).
        claimed = conn.execute("UPDATE drafts SET status = 'posting' WHERE id = ? AND status = 'drafted'", (row["id"],))
        conn.commit()
        if claimed.rowcount != 1:
            continue
        payload = json.loads(row["payload"])
        n = len(payload["draft"].get("captions", []))
        image = payload.get("image_path")
        image = image if image and Path(image).exists() else None

        forum = forum_id(cfg)
        with_buttons = use_buttons(cfg)

        def card(with_image: bool) -> dict:
            return discord.build_card(row["id"], payload["product"], payload["quote"], payload["draft"],
                                      payload["warnings"], has_image=with_image, buttons=with_buttons,
                                      repost_note=repost.card_note(payload))

        def send(with_image: bool) -> str:
            if not forum:
                return discord.post_card(channel, card(with_image), n, image_path=image if with_image else None)
            product = payload["product"]
            name = f"#{row['id']} · {product.get('brand', '')} {product.get('name', '')}"
            return discord.post_forum_card(forum, name, card(with_image), n,
                                           tags=[discord.forum_tag_id(forum, "pending")],
                                           image_path=image if with_image else None,
                                           components=buttons.caption_components(row["id"], n)
                                           if with_buttons else None)

        try:
            try:
                message_id = send(bool(image))
            except Exception as err:
                if not image:
                    raise
                print(f"! image upload failed for draft #{row['id']}, sending card without it: {err}", file=sys.stderr)
                message_id = send(False)
        except Exception as err:  # one bad card must not stop the rest of the day's drafts
            print(f"! card for draft #{row['id']} failed: {err}", file=sys.stderr)
            db.set_status(conn, row["id"], "drafted")  # release the claim so the next `post` retries it
            failed.append(row["id"])
            continue
        if forum:  # the post's first message is the caption card; image cards follow inside the same post
            payload.update(forum=True, thread_id=message_id, forum_tag="pending")
            if with_buttons:
                buttons.register(conn, message_id, row["id"], buttons.CAPTION, n=n)
            else:
                try:
                    payload["style_message_id"] = discord.post_style_picker(message_id)
                except Exception as err:  # without it the draft just gets the default style
                    print(f"! style picker for draft #{row['id']}: {err}", file=sys.stderr)
            db.set_status(conn, row["id"], "pending", discord_message_id=message_id,
                          payload=json.dumps(payload, ensure_ascii=False))
            new_posts.append((row["id"], payload["product"], message_id))
        else:
            db.set_status(conn, row["id"], "pending", discord_message_id=message_id)
        print(f"card for draft #{row['id']} -> message {message_id}")
        time.sleep(1)
    if new_posts:
        announce_new_posts(channel, forum_id(cfg), new_posts)
    if failed:  # make the run fail (n8n shows it red, run.sh alerts) instead of failing silently
        raise RuntimeError(f"{len(failed)} card(s) not sent (drafts {', '.join(f'#{i}' for i in failed)}); "
                           "they stay drafted: fix the cause (e.g. DISCORD_BOT_TOKEN in .env), then run: post")


NO_SUPPORTING = re.compile(r"(không|ko|k|bỏ)\s*(dùng\s*|kèm\s*)?ảnh\s*phụ", re.I)
SUPPORT_COMMAND = re.compile(r"(thêm|them|bỏ|bo)\s+(?:ảnh|anh)\s+(?:số\s+)?(-?\d+)", re.I)
ADD_PHOTO = re.compile(r"\b(?:thêm|them)\b", re.I)
MAX_SOURCE_BYTES = 15 * 1024 * 1024
MIN_SOURCE_SIDE = 300
IMAGE_EXT = re.compile(r"\.(jpe?g|png|webp)(\?|$)", re.I)
CONDITIONER = r"xả|conditioner|spülung"
PHOTO_NUMBER = re.compile(rf"\s*(?:(?:{CONDITIONER})\s+)?(?:số\s*)?(\d+)"
                          rf"(?:\s+(?:{CONDITIONER}))?\s*", re.I)
PHOTO_WAIT = dt.timedelta(minutes=10)


def source_url(message: dict) -> str | None:
    """The image the owner sent: an attached picture, else the first link in the text."""
    for att in message.get("attachments") or []:
        if (att.get("content_type") or "").startswith("image/") or IMAGE_EXT.search(att.get("filename") or ""):
            return att.get("url")
    link = re.search(r"https?://\S+", message.get("content") or "")
    return link.group(0).rstrip(">)") if link else None


def gallery_pick(conn, draft_id: int, text: str, allow_number: bool = False) -> str | None:
    """'ảnh 3' (or 'xả ảnh 2' for a pair's conditioner): that photo from the product page's gallery."""
    pick = re.search(r"ảnh\s*(?:số\s*)?(\d+)", text, re.I)
    if not pick and allow_number:
        pick = PHOTO_NUMBER.fullmatch(text)
    if not pick:
        return None
    product = json.loads(conn.execute("SELECT payload FROM drafts WHERE id = ?", (draft_id,)).fetchone()[0])["product"]
    if product.get("pair") and re.search(CONDITIONER, text, re.I):
        product = product["pair"]
    gallery = product.get("gallery") or []
    n = int(pick.group(1))
    return gallery[n - 1] if 1 <= n <= len(gallery) else None


def replace_source(conn, draft_id: int, url: str, text: str = "", fetch=None) -> str:
    """Swap the product photo the AI image will be made from. Returns which bottle changed ('' for a single product).

    The photo must be a real image of at least 300 px; it is stored under data/sources/ and the
    original link is kept in `source_original`. Product, caption and price stay as they are.
    """
    import io

    from PIL import Image

    data = (fetch or fetch_bytes)(url)
    if len(data) > MAX_SOURCE_BYTES:
        raise ValueError("ảnh lớn hơn 15 MB")
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        raise ValueError("không phải file ảnh") from None
    if min(img.size) < MIN_SOURCE_SIDE:
        raise ValueError(f"ảnh quá nhỏ ({img.width}×{img.height}, cần tối thiểu {MIN_SOURCE_SIDE} px)")
    row = conn.execute("SELECT payload FROM drafts WHERE id = ?", (draft_id,)).fetchone()
    payload = json.loads(row["payload"])
    product = payload["product"]
    to_pair = bool(product.get("pair")) and re.search(CONDITIONER, text, re.I) is not None
    target = product["pair"] if to_pair else product
    out = DATA / "sources" / f"draft-{draft_id}-{'pair' if to_pair else 'main'}-{int(time.time())}.jpg"
    out.parent.mkdir(parents=True, exist_ok=True)
    img.convert("RGB").save(out, "JPEG", quality=92)
    target.setdefault("source_original", target.get("image_url"))
    target["image_url"] = out.resolve().as_uri()
    target["source_replaced_from"] = url.split("?")[0]
    payload.pop("packaging_facts", None)  # facts described the old photo
    payload.pop("prefetch", None)         # prefetched scene used the old photo
    payload["photo_received"] = True
    db.set_payload(conn, draft_id, payload)
    return ("dầu xả" if to_pair else "dầu gội") if product.get("pair") else ""


def cmd_source_replies(cfg: dict, conn) -> set[str]:
    """Route owner photos to caption or picker prompts before reading approvals."""
    from babebasket import discord

    channel = cfg["discord"]["channel_id"]
    owners = {str(o) for o in cfg["discord"].get("owner_user_ids", [])}
    cards, prompts, waiting = {}, {}, {}
    channels = {channel: (cards, prompts, waiting)}
    for row in db.drafts(conn, "pending"):
        if not row["discord_message_id"]:
            continue
        draft_id = row["id"]
        cards[row["discord_message_id"]] = (draft_id, None)
        payload = json.loads(row["payload"])
        if prompt := payload.get("photo_prompt"):
            prompts[prompt] = row["discord_message_id"]
            if not payload.get("photo_received"):
                waiting[prompt] = row["discord_message_id"]
    for row in db.drafts(conn, "image_pending"):
        payload = json.loads(row["payload"])
        picker = payload.get("picker") or {}
        if picker.get("photo_received") or not (prompt := picker.get("photo_prompt")):
            continue
        cards, prompts, waiting = channels.setdefault(discord.draft_channel(cfg, payload), ({}, {}, {}))
        prompts[prompt] = prompt
        waiting[prompt] = prompt
        cards[prompt] = (row["id"], payload)
    handled = set()
    for draft_channel, (cards, prompts, waiting) in channels.items():
        key = "source_replies_seen" if draft_channel == channel else f"source_replies_seen_{draft_channel}"
        try:
            handled.update(read_source_replies(conn, draft_channel, owners, cards, prompts, waiting, key))
        except Exception as err:
            print(f"! source photos in Discord channel {draft_channel}: {err}", file=sys.stderr)
    return handled


def read_source_replies(conn, channel: str, owners: set[str], cards: dict, prompts: dict,
                        waiting: dict, key: str) -> set[str]:
    from babebasket import coupons, discord

    if not cards:
        return set()
    seen = coupons._kv(conn, key) or "0"
    numeric = [int(m) for m in cards if str(m).isdigit()]
    after = str(max(int(seen), min(numeric) - 1 if numeric else 0))
    handled = set()
    for m in discord.replies_after(channel, after):
        after = m["id"]
        author = m.get("author") or {}
        if not author.get("id") or author.get("bot") or (owners and str(author["id"]) not in owners):
            continue
        reference = m.get("message_reference") or {}
        target = reference.get("message_id")
        card = prompts.get(target, target)
        text = m.get("content") or ""
        photo = source_url(m)
        if not reference:
            # A plain message can answer a prompt only if it was sent after the prompt.
            eligible = [prompt for prompt, destination in waiting.items() if int(m["id"]) > int(prompt)
                        and (photo or m.get("attachments") or
                             (destination != prompt and gallery_pick(conn, cards[destination][0], text, allow_number=True)))]
            if not eligible:
                continue
            if len(eligible) > 1:
                handled.add(m["id"])
                brief(conn, channel, m["id"], "📷 Có vài draft đang chờ ảnh. Bạn bấm Reply vào tin nhắn "
                                                "đang hỏi ảnh của draft muốn gửi nha.")
                continue
            target = eligible[0]
            card = waiting[target]
        if card not in cards:
            continue
        prompted = not reference or target in prompts
        draft_id, picker_payload = cards[card]
        if picker_payload is not None:
            url = photo or next((a.get("url") for a in m.get("attachments") or []), None)
            if url:
                handled.add(m["id"])
                if receive_picker_photo(conn, draft_id, picker_payload, url, channel, m["id"]):
                    waiting.pop(card, None)
                    cards.pop(card)
            continue
        url = photo or gallery_pick(conn, draft_id, text, allow_number=prompted)
        if not url and prompted and m.get("attachments"):
            url = m["attachments"][0].get("url")
        if not url:
            continue
        handled.add(m["id"])
        try:
            which = replace_source(conn, draft_id, url, text)
        except Exception as err:
            brief(conn, channel, card, f"⚠️ Không dùng được ảnh này: {str(err)[:150]}. "
                                         "Gửi ảnh JPG/PNG khác hoặc link trực tiếp tới ảnh.")
            print(f"! draft #{draft_id}: source photo not usable: {err}", file=sys.stderr)
        else:
            waiting = {p: c for p, c in waiting.items() if c != card}
            brief(conn, channel, card, f"📷 Đã thay ảnh gốc{' ' + which if which else ''} cho draft #{draft_id}. "
                                         "Bấm ✅ khi sẵn sàng: ảnh AI sẽ dùng ảnh mới.")
            print(f"draft #{draft_id}: source photo replaced")
    coupons._kv(conn, key, after)
    return handled


def wish_panel(cfg: dict) -> str:
    """The 🔎 request post in the review forum (not pinned: 📊 Tổng quan holds the forum's single pin)."""
    from babebasket import discord

    return discord.create_post(forum_id(cfg), "🔎 Yêu cầu sản phẩm", wishes.panel_card())


def cmd_check(cfg: dict, conn) -> None:
    from babebasket import discord

    main = cfg["discord"]["channel_id"]
    owners = cfg["discord"].get("owner_user_ids", [])
    discord.BUTTON_TAPS = buttons.emoji_taps(conn)  # button cards: taps recorded by the bot, no reaction reads
    waiting = db.drafts(conn, "pending")
    in_main = [r["discord_message_id"] for r in waiting
               if r["discord_message_id"] and card_channel(cfg, json.loads(r["payload"])) == main]
    try:  # one listing call covers every waiting card there; without it each card is a separate (rate-limited) GET
        discord.prime_messages(main, in_main)
    except Exception as err:
        print(f"! caption cards listing: {err}", file=sys.stderr)
    for row in waiting:
        payload = json.loads(row["payload"])
        channel = card_channel(cfg, payload)  # a forum post is its own channel (own rate-limit bucket)
        n = len(payload["draft"].get("captions", []))
        if str(row["discord_message_id"]) not in discord._PRIMED:
            time.sleep(0.5)  # a card the listing missed is read on its own: stay under Discord's rate limit
        try:
            decision = discord.read_decision(channel, row["discord_message_id"], n, owners,
                                             payload.get("style_message_id"))
        except Exception as err:  # e.g. a deleted card (404): skip it, keep reading the others
            print(f"! caption card of draft #{row['id']}: {err}", file=sys.stderr)
            continue
        if not decision:
            continue
        if decision.get("photo") and decision["status"] != "rejected" and not payload.get("photo_prompt"):
            pair_note = '\nẢnh dầu xả: ghi thêm chữ "xả".' if payload["product"].get("pair") else ""
            try:
                payload["photo_prompt"] = discord.reply(
                    channel, row["discord_message_id"],
                    f"📷 Draft #{row['id']}: gửi ảnh sản phẩm bạn muốn dùng vào kênh này (không cần bấm Reply):\n"
                    "• kéo thả hoặc đính kèm ảnh, hoặc\n"
                    "• dán link ảnh, hoặc\n"
                    "• gõ số ảnh của shop trong lưới ảnh ở thẻ (vd: 2)"
                    f"{pair_note}\nGửi xong thì bấm ✅.",
                )
            except Exception as err:
                print(f"! photo prompt for draft #{row['id']}: {err}", file=sys.stderr)
                continue
            payload["photo_wait_since"] = db.now()
            db.set_payload(conn, row["id"], payload)
        if decision["status"] == "pending":
            continue
        approved = decision["status"] == "approved"
        now = db.now()
        if approved and payload.get("photo_prompt") and not payload.get("photo_received"):
            since = dt.datetime.fromisoformat(payload["photo_wait_since"])
            if dt.datetime.fromisoformat(now) - since < PHOTO_WAIT:
                continue
        fields = {"chosen_caption": decision["caption"], "decided_at": now}
        if approved:
            image_cfg = cfg.get("image", {})
            style = scene.resolve_style(image_cfg, decision.get("style") or image_cfg.get("default_style") or "k0")
            payload["style"] = style
            fields["payload"] = json.dumps(payload, ensure_ascii=False)
        db.set_status(conn, row["id"], decision["status"], **fields)
        if approved:
            note = " (đã chọn số đầu tiên trong các số đã bấm)" if decision.get("multiple") else ""
            style_note = " (đã chọn kiểu đầu tiên trong các kiểu đã bấm)" if decision.get("multiple_styles") else ""
            brief(conn, channel, row["discord_message_id"],
                          f"✅ Đã nhận draft #{row['id']}, caption {decision['caption']}{note}, "
                          f"kiểu {discord.STYLE_LABELS[style]}{style_note}. ⏳ Đang tạo ảnh, "
                          "khoảng 1 phút nữa thẻ ảnh sẽ hiện ngay dưới đây.")
            try:
                discord._react(channel, row["discord_message_id"], [discord.WAIT])
            except Exception as err:
                print(f"! ⏳ on draft #{row['id']}: {err}", file=sys.stderr)
        else:
            brief(conn, channel, row["discord_message_id"], f"❌ Draft #{row['id']} rejected.")
        print(f"draft #{row['id']}: {decision['status']} (caption {decision['caption']})")


def run_coupons(cfg: dict, conn) -> None:
    """Read #coupons; a problem there must never stop approvals or the daily run."""
    from babebasket import coupons

    try:
        coupons.process_channel(cfg, conn)
    except Exception as err:
        print(f"! coupons: {err}", file=sys.stderr)
    usage.flush(conn, None)


def ai_daily_left(cfg: dict, conn) -> int:
    """AI image requests still allowed today (ignores per-post cap)."""
    ic = cfg.get("image", {})
    if not ic.get("enabled", True):
        return 0
    return max(0, ic.get("max_per_day", 4) - db.image_calls_today(conn))


def ai_tries_left(cfg: dict, conn, draft_id: int) -> int:
    """Paid AI image requests still allowed for this draft, within the daily cap."""
    ic = cfg.get("image", {})
    if not ic.get("enabled", True):
        return 0
    per_post = ic.get("max_per_post", 2) - db.image_calls_for(conn, draft_id)
    return max(0, min(per_post, ai_daily_left(cfg, conn)))


def fit_post_ratio(img, low: float = 0.8, high: float = 1.91):
    """Pad (white, never crop) a photo into Instagram's allowed width/height range 4:5 … 1.91:1.
    2026-11-23: a 530×1200 Rossmann packshot (0.44) made Instagram reject the whole carousel."""
    from PIL import Image

    ratio = img.width / img.height
    if low <= ratio <= high:
        return img
    if ratio < low:
        size = (round(img.height * low), img.height)
    else:
        size = (img.width, round(img.width / high))
    canvas = Image.new("RGB", size, "white")
    canvas.paste(img, ((size[0] - img.width) // 2, (size[1] - img.height) // 2))
    return canvas


def attachable_photos(urls: list[str], fetch=None, max_side: int = 1440) -> list[bytes]:
    """Supporting photos as JPEG bytes to upload with the image card (Instagram takes JPEG only; Rossmann serves PNG).
    A photo that cannot be fetched or read is skipped: the post then simply has one photo less."""
    import io
    from urllib.request import url2pathname

    from PIL import Image, ImageOps

    out = []
    for url in urls[:MAX_POST_PHOTOS - 1]:
        try:
            data = Path(url2pathname(url[7:])).read_bytes() if url.startswith("file://") else (fetch or fetch_bytes)(url)
            with Image.open(io.BytesIO(data)) as source:
                img = ImageOps.exif_transpose(source)
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGBA")
                bg = Image.new("RGB", img.size, "white")
                bg.paste(img, mask=img.split()[-1])
                img = bg
            img = fit_post_ratio(img.convert("RGB"))
            img.thumbnail((max_side, max_side))
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=90)
            out.append(buf.getvalue())
        except Exception as err:
            print(f"! supporting photo skipped ({url.split('?')[0][-60:]}): {err}", file=sys.stderr)
    return out


def variant_states(payload: dict) -> list[dict]:
    """Per-variant page status list (index 0 = Trang 2). Synthesizes 'ok' entries for older drafts."""
    if "variant_states" in payload:
        return payload["variant_states"]
    pages = payload.get("variant_pages") or []
    return [{"page": i + 2, "status": "ok", "url": url, "path": "", "scene_path": ""} for i, url in enumerate(pages)]


def failed_variant_pages(payload: dict) -> list[int]:
    return [s["page"] for s in variant_states(payload) if s.get("status") == "failed"]


def variant_button_info(payload: dict) -> list[dict]:
    variants = payload["product"].get("variants") or []
    states = variant_states(payload)
    if not states and variants:
        return []
    return [{"page": s["page"], "status": s.get("status", "ok"),
             "name": (variants[i].get("name") or "")[:60] if i < len(variants) else ""}
            for i, s in enumerate(states)]


def image_review_notes(payload: dict) -> list[str]:
    notes = [payload["image_note"]] if payload.get("image_note") else []
    fidelity = payload.get("fidelity") or {}
    if fidelity.get("match") is False:
        notes.append("⚠️ Có thể khác bao bì thật: " + " · ".join(fidelity.get("problems", []))
                     + ". Bấm ✏️ để sửa hoặc ❌ để bỏ.")
    failed = failed_variant_pages(payload)
    if failed:
        pages_str = ", ".join(str(p) for p in failed)
        notes.append(f"⚠️ Trang {pages_str} chưa vẽ được (bấm 🔄 để vẽ lại, hoặc bấm ✅ để đăng bỏ qua trang lỗi).")
    return notes


def photo_candidates(payload: dict) -> list[dict]:
    """Use shop order with the original packshot first and owner photos last."""
    product = payload["product"]
    packshot = product.get("source_original") or product.get("image_url")
    candidates = [{"url": packshot, "type": "packshot", "source": "packshot"}] if packshot else []
    # A line's version pages come right after the packshot: the 9-photo cap must never cut them off.
    candidates.extend({"url": url, "type": "owner", "source": "owner"} for url in payload.get("variant_pages") or [])
    gallery = payload.get("photo_gallery")
    if gallery is None:  # a draft planned before pickers were introduced
        gallery = [{"url": scene.small_jpg(url, 1200), "type": "other"} for url in product.get("gallery") or []]
    candidates.extend({"url": photo["url"], "type": photo["type"], "source": "shop"} for photo in gallery)
    previous = (payload.get("picker") or {}).get("candidates", [])
    candidates.extend(photo for photo in previous if photo["source"] == "shop")
    owners = [p["url"] for p in previous if p["source"] == "owner"]
    owners.extend(p["image_url"] for p in (product, product.get("pair") or {}) if p.get("source_replaced_from"))
    for url in payload.get("supporting") or []:
        if url.startswith("file://"):
            owners.append(url)
        else:
            candidates.append({"url": url, "type": "other", "source": "shop"})
    candidates.extend({"url": url, "type": "owner", "source": "owner"} for url in owners)
    unique = {}
    for photo in candidates:
        unique.setdefault(scene.small_jpg(photo["url"], 1200), photo)
    return list(unique.values())[:MAX_POST_PHOTOS - 1]


def candidate_indexes(candidates: list[dict], urls: list[str]) -> list[int]:
    indexes = {scene.small_jpg(photo["url"], 1200): i for i, photo in enumerate(candidates, 1)}
    return list(dict.fromkeys(indexes[key] for url in urls if (key := scene.small_jpg(url, 1200)) in indexes))


def image_card_version(cfg: dict, payload: dict) -> dict:
    return {"version": payload.get("image_versions", 1), "max_versions": cfg.get("image", {}).get("max_per_post", 2),
            "in_thread": bool(payload.get("thread_id")), "last_feedback": payload.get("last_image_feedback", "")}


def upload_image_card(cfg: dict, conn, row, payload: dict, path: str, notes: list[str],
                      *, require_all_photos: bool = False, candidates: list[dict] | None = None) -> str | None:
    """Upload the hero and supporting JPEGs, then save the exact set and order shown on the card."""
    from babebasket import discord

    supporting, extra = [], []
    urls = payload.get("supporting") or []
    if candidates is not None:
        urls = [candidates[i - 1]["url"] for i in candidate_indexes(candidates, urls)]
    for url in urls[:MAX_POST_PHOTOS - 1]:
        if photo := attachable_photos([url]):
            supporting.append(url)
            extra.append(photo[0])
        elif require_all_photos:
            return None
    edits_left = ai_tries_left(cfg, conn, row["id"])
    retry = payload.get("image_source") == "fallback"  # no AI image on this card: offer 🔄 to ask again
    old_card = payload.get("image_message_id")
    reply_to = None if payload.get("thread_id") else row["discord_message_id"]
    card = discord.build_image_card(row["id"], payload["product"], payload["image_source"], edits_left,
                                    "\n".join(notes), reply_to=reply_to, supporting=supporting,
                                    has_text=can_reletter(payload), attached=len(extra), picker=bool(candidates),
                                    buttons=use_buttons(cfg, payload), **image_card_version(cfg, payload))
    channel = discord.draft_channel(cfg, payload)
    thread = {"in_thread": True} if payload.get("thread_id") else {}  # legacy call stays as it was
    if use_buttons(cfg, payload):
        v_info = variant_button_info(payload)
        daily_left = ai_daily_left(cfg, conn)
        thread["components"] = buttons.image_components(row["id"], edits_left=edits_left,
                                                        has_text=can_reletter(payload), retry=retry,
                                                        variants=v_info, daily_left=daily_left)
    message_id = discord.post_image_card(channel, card, path, edits_left, extra, **thread)
    if use_buttons(cfg, payload):
        buttons.register(conn, message_id, row["id"], buttons.IMAGE, edits_left=edits_left,
                         has_text=can_reletter(payload), retry=retry,
                         variants=v_info, daily_left=daily_left)
    payload.update(image_message_id=message_id, supporting=supporting, supporting_attached=len(extra))
    if candidates:
        selected = candidate_indexes(candidates, supporting)
        payload["picker"] = {"message_id": None, "candidates": candidates, "selected": selected, "default": selected}
        payload["image_card_note"] = "\n".join(notes)
    payload.pop("unposted_image", None)
    db.set_status(conn, row["id"], "image_pending", payload=json.dumps(payload, ensure_ascii=False))
    if old_card and old_card != message_id:
        try:
            discord.mark_old_image_card(channel, old_card, payload.get("image_versions", 1))
        except Exception as err:
            print(f"! old image card for draft #{row['id']}: {err}", file=sys.stderr)
    return message_id


def _build_variant_page(cfg: dict, payload: dict, draft_id: int, idx: int, ai: bool,
                        *, feedback: str = "", previous: bytes | None = None, attempt: int = 0) -> tuple[dict, bool]:
    """Build one variant page (idx 0 = Trang 2). Returns (state_dict, gemini_refused)."""
    from babebasket import gemini_web

    variant = (payload["product"].get("variants") or [])[idx]
    details = payload.get("variant_details") or []
    page = {"product": dict(variant, mood_seed=payload["product"].get("product_id")),
            "detail": details[idx] if idx < len(details) else {},
            "draft": payload.get("draft") or {}, "style": "k1"}
    suffix = f"-r{attempt}" if attempt else ""
    out = DATA / "images" / f"draft-{draft_id}-variant{idx + 1}{suffix}.jpg"
    try:
        path = build_image(page, out, cfg, ai=ai, feedback=feedback if ai else "", previous=previous)
    except Exception as err:
        print(f"! variant page {idx + 1} for draft #{draft_id}: {err}", file=sys.stderr)
        path = None
    refused = ai and (cfg.get("image", {}).get("backend") == "gemini_web") and gemini_web.last_refused
    ok = bool(path) and (not ai or page.get("image_source") != "fallback")
    if ok:
        return ({"page": idx + 2, "status": "ok", "url": Path(path).resolve().as_uri(),
                 "path": str(path), "scene_path": page.get("scene_path", "")}, refused)
    return ({"page": idx + 2, "status": "failed", "url": "", "path": "", "scene_path": ""}, refused)


def make_variant_pages(cfg: dict, payload: dict, draft_id: int, ai: bool, conn=None, *, reserve: int = 0) -> list[str]:
    """One image per other variant of the line (owner 2026-12-09): a 🎨 flat lay with props from its own scent,
    no text. Made once per draft; an edit (✏️) only remakes the first page. Records per-page ok/failed status in
    payload['variant_states']; failed pages are left out so plain backgrounds are never shown as finished pages."""
    states = []
    variants = payload["product"].get("variants") or []
    for idx in range(len(variants)):
        if conn is not None and ai and ai_daily_left(cfg, conn) <= reserve:
            states.append({"page": idx + 2, "status": "failed", "url": "", "path": "", "scene_path": ""})
            continue
        state, refused = _build_variant_page(cfg, payload, draft_id, idx, ai=ai)
        states.append(state)
        if conn is not None and ai and (state["status"] == "ok" or not refused):
            db.log_image_call(conn, None, state["status"] == "ok")
    payload["variant_states"] = states
    return [s["url"] for s in states if s["status"] == "ok" and s.get("url")]


def regenerate_variant_page(cfg: dict, conn, row, payload: dict, page_num: int, feedback: str = "") -> None:
    """Regenerate ONE variant page (page_num >= 2) with a single Gemini call, update payload, and re-post the card.
    Counts against the daily Gemini cap, not against the main image's max_per_post."""
    from babebasket import discord

    draft_id = row["id"]
    channel = discord.draft_channel(cfg, payload)
    variants = payload["product"].get("variants") or []
    idx = page_num - 2
    if not (0 <= idx < len(variants)):
        brief(conn, channel, payload["image_message_id"], f"Không có Trang {page_num} trong bài này nha.")
        return
    states = list(variant_states(payload))
    while len(states) < len(variants):
        states.append({"page": len(states) + 2, "status": "failed", "url": "", "path": "", "scene_path": ""})
    prev = states[idx]
    previous = None
    if feedback and prev.get("status") == "ok" and prev.get("scene_path") and Path(prev["scene_path"]).exists():
        previous = Path(prev["scene_path"]).read_bytes()
    attempt = payload.get("image_versions", 1) + 1
    new_state, refused = _build_variant_page(cfg, payload, draft_id, idx, ai=True,
                                             feedback=feedback, previous=previous, attempt=attempt)
    usage.flush(conn, draft_id)
    ok = new_state["status"] == "ok"
    if ok or not refused:
        db.log_image_call(conn, None, ok)
    notes = []
    if ok:
        old_urls = {s["url"] for s in states if s.get("url")} | set(payload.get("variant_pages") or [])
        prev_url = prev.get("url")
        states[idx] = new_state
        payload["variant_states"] = states
        ok_pages = [s["url"] for s in states if s.get("status") == "ok" and s.get("url")]
        payload["variant_pages"] = ok_pages
        payload["supporting"] = ok_pages + [u for u in payload.get("supporting") or []
                                            if u not in old_urls and u not in ok_pages]
        if prev_url and payload.get("picker"):
            payload["picker"]["candidates"] = [p for p in payload["picker"].get("candidates", [])
                                               if p.get("url") != prev_url]
        if feedback:
            notes.append(f"✏️ Đã sửa Trang {page_num} theo ghi chú: “{feedback[:300]}”")
        else:
            notes.append(f"🔄 Đã vẽ lại Trang {page_num}.")
    else:
        if prev.get("status") == "ok":
            notes.append(f"⚠️ Trang {page_num} chưa vẽ lại được lần này (giữ ảnh cũ).")
        else:
            states[idx] = new_state
            payload["variant_states"] = states
            notes.append(f"⚠️ Trang {page_num} chưa vẽ được lần này (Gemini lỗi hoặc đang bận).")
    notes.extend(image_review_notes(payload))
    payload["image_versions"] = attempt
    if feedback:
        payload["last_image_feedback"] = f"Trang {page_num}: {feedback}"
    # Saved before the Discord card goes out: if posting fails, the next check retries uploading this card.
    payload["unposted_image"] = {"path": payload["image_path"], "version": attempt, "feedback": "", "text": "",
                                 "notes": notes}
    db.set_payload(conn, draft_id, payload)
    upload_image_card(cfg, conn, row, payload, payload["image_path"], notes, candidates=photo_candidates(payload))
    if payload.get("picker"):
        try:
            update_picker(cfg, conn, row, payload, set())
        except Exception as err:
            print(f"! photo picker for draft #{draft_id}: {err}", file=sys.stderr)
    print(f"draft #{draft_id}: variant page {page_num} {'ok' if ok else 'failed'}")


def send_image_card(cfg: dict, conn, row, payload: dict, ai: bool, note: str = "", feedback: str = "",
                    text: str = "") -> None:
    """Make the post image (AI if allowed, else plain) and send it to Discord for approval.

    With `feedback`, the previous AI scene (if any) is edited as asked instead of starting over.
    With `text` (🔤), only the words on the image change: the same scene is lettered again, no AI call.
    """
    from babebasket import discord

    draft_id = row["id"]
    channel = discord.draft_channel(cfg, payload)
    main = cfg["discord"]["channel_id"]
    if text and not can_reletter(payload):
        discord.reply(channel, payload["image_message_id"], discord.TEXT_STYLE_NOTICE)
        return
    notes = [note] if note else []
    use_ai = ai and ai_tries_left(cfg, conn, draft_id) > 0
    if ai and not use_ai:
        notes.append("AI image limit reached (see [image] in config.toml), so this is the plain background.")
    if not payload["product"].get("image_url"):  # no product photo at all: text-only post
        db.set_status(conn, draft_id, "ready")
        discord.reply(card_channel(cfg, payload), row["discord_message_id"],
                      f"ℹ️ Draft #{draft_id} has no product photo, so it will be posted as text only.")
        return
    if "photo_rule" not in payload and not text:
        gallery = classified_gallery(payload["product"], cfg)
        supporting, evidence = plan_photos(payload, cfg, gallery=gallery)
        payload.setdefault("supporting", supporting)  # keep any selection already saved by the old flow
        payload.update(evidence=evidence, photo_rule=photo_plan(payload, cfg)["rule"], photo_gallery=gallery)
        db.set_payload(conn, draft_id, payload)
        usage.flush(conn, draft_id)
    main_refused = False
    version = payload.get("image_versions", 0) + 1
    old_ai_image = payload.get("image_path") if payload.get("image_source") == "gemini" else None
    unposted = payload.get("unposted_image") or {}
    if (unposted.get("path") and Path(unposted["path"]).exists() and unposted.get("feedback", "") == feedback
            and unposted.get("text", "") == text):
        # Made and paid for on an earlier run whose Discord card failed: send that image, do not make a new one.
        path, version, use_ai, notes = unposted["path"], unposted["version"], False, unposted.get("notes", notes)
    elif text:
        payload["labels_override"] = labels_from_reply(text, labels_for(payload))
        path = reletter(payload, DATA / "images" / f"draft-{draft_id}-v{version}.jpg")
        use_ai = False
        notes.insert(0, "🔤 Đã đổi chữ trên ảnh (không dùng AI, không tốn phí).")
    elif (ai and not feedback and version == 1 and not payload.get("style") and old_ai_image
          and Path(old_ai_image).exists()):
        # Reuse a legacy image when the draft was approved without recording a style.
        payload["image_versions"] = version
        use_ai, path = False, old_ai_image
    else:
        previous = None
        scene_path = payload.get("scene_path")
        if feedback and use_ai and payload.get("image_source") == "gemini" and scene_path and Path(scene_path).exists():
            previous = Path(scene_path).read_bytes()
        path = build_image(payload, DATA / "images" / f"draft-{draft_id}-v{version}.jpg", cfg, ai=use_ai,
                           feedback=feedback if use_ai else "", previous=previous)
        from babebasket import gemini_web  # read now: the variant pages below call Gemini too

        main_refused = (cfg.get("image", {}).get("backend") == "gemini_web") and gemini_web.last_refused
        usage.flush(conn, draft_id)
        if feedback and use_ai and not payload.get("thread_id"):
            notes.insert(0, f"✏️ {'Edited' if previous else 'New image'} with your note: “{feedback[:300]}”")
    if path is None:  # photo download failed: nothing was paid for; stay put and retry on the next check
        raise RuntimeError("product photo download failed; will retry")
    if (payload["product"].get("variants") and "variant_states" not in payload
            and not payload.get("variant_pages") and not text):
        if not use_ai:  # no AI available (cap reached, disabled, or reusing unposted): never make plain backgrounds
            payload["variant_states"] = [{"page": i + 2, "status": "failed", "url": "", "path": "", "scene_path": ""}
                                         for i in range(len(payload["product"]["variants"]))]
            pages = []
        else:
            pages = make_variant_pages(cfg, payload, draft_id, ai=True, conn=conn, reserve=1)
            usage.flush(conn, draft_id)
        total_variants = len(payload["product"]["variants"])
        payload["variant_pages"] = pages
        if pages:
            payload["supporting"] = pages + [u for u in payload.get("supporting") or [] if u not in pages]
            if len(pages) == total_variants:
                notes.append(f"🎨 {len(pages)} trang cho các phiên bản khác (flat lay theo mùi, không chữ).")
            else:
                notes.append(f"🎨 {len(pages)}/{total_variants} trang phiên bản khác đã vẽ xong (flat lay theo mùi, không chữ).")
        db.set_payload(conn, draft_id, payload)
    if not unposted.get("path") or unposted.get("path") != path:
        payload["image_versions"] = version
        if use_ai:
            ok = payload.get("image_source") == "gemini"
            if ok or not main_refused:  # Gemini refusing to draw is not a try the owner used up
                db.log_image_call(conn, draft_id, ok)
            if not ok:
                again = (" Bấm 🔄 Thử lại khi bạn muốn, hoặc dùng ảnh này."
                         if use_buttons(cfg, payload) and ai_tries_left(cfg, conn, draft_id) > 0 else "")
                notes.append("⚠️ Ảnh AI chưa vẽ được lần này (Gemini lỗi hoặc đang bận), đây là ảnh nền trơn." + again)
        notes.extend(image_review_notes(payload))
        if feedback or text:
            payload["last_image_feedback"] = feedback or text
        # Saved before the Discord card goes out: if posting fails, the next run resends this image.
        payload["unposted_image"] = {"path": path, "version": version, "feedback": feedback, "text": text,
                                     "notes": notes}
        db.set_payload(conn, draft_id, payload)
    if not payload.get("thread_id") and not payload.get("image_message_id"):
        product = payload["product"]
        name = f"#{draft_id} · {product.get('brand', '')} {product.get('name', '')}"
        try:
            payload["thread_id"] = discord.start_thread(main, row["discord_message_id"], name)
        except Exception as err:
            print(f"! thread for draft #{draft_id}: {err}", file=sys.stderr)
        else:
            db.set_payload(conn, draft_id, payload)
    upload_image_card(cfg, conn, row, payload, path, notes, candidates=photo_candidates(payload))
    if payload.get("picker"):
        try:
            update_picker(cfg, conn, row, payload, set())
        except Exception as err:  # keep the posted image card and retry the picker next check
            print(f"! photo picker for draft #{draft_id}: {err}", file=sys.stderr)
    try:  # the image card is there: the caption card no longer waits
        discord.unreact(card_channel(cfg, payload), row["discord_message_id"], discord.WAIT)
    except Exception:
        pass
    print(f"draft #{draft_id}: image card v{version} ({payload['image_source']})")


def cmd_images(cfg: dict, conn) -> None:
    """Caption-approved drafts get their post image now."""
    for row in db.drafts(conn, "approved"):
        try:
            send_image_card(cfg, conn, row, json.loads(row["payload"]), ai=True)
        except Exception as err:  # one bad image must not block the others; retried on the next check
            print(f"! image for draft #{row['id']}: {err}", file=sys.stderr)


def prefetch_images(cfg: dict, conn) -> int | None:
    """Pre-generate ONE AI scene for the oldest waiting caption card while it awaits approval (gemini_web only)."""
    from babebasket import gemini_web

    ic = cfg.get("image", {})
    if not ic.get("enabled", True) or ic.get("backend") != "gemini_web":
        return None
    if gemini_web.paused() > 0 or db.drafts(conn, "approved") or ai_daily_left(cfg, conn) <= 0:
        return None
    max_tries = int(ic.get("prefetch_max_tries", 2))
    retry_minutes = float(ic.get("prefetch_retry_minutes", 10))
    now_dt = dt.datetime.fromisoformat(db.now())
    for row in db.drafts(conn, "pending"):
        payload = json.loads(row["payload"])
        if not (payload.get("product") or {}).get("image_url"):
            continue
        if payload.get("prefetch"):
            continue
        if payload.get("prefetch_tries", 0) >= max_tries:
            continue
        if prefetch_at := payload.get("prefetch_at"):
            if now_dt < dt.datetime.fromisoformat(prefetch_at) + dt.timedelta(minutes=retry_minutes):
                continue
        draft_id = row["id"]
        style = scene.resolve_style(ic, payload.get("style"))
        if style == "k4":  # texture images need the shop's evidence photos, picked only after approval
            continue
        payload_copy = copy.deepcopy(payload)
        payload_copy["style"] = style
        try:
            build_image(payload_copy, DATA / "images" / f"prefetch-{draft_id}.jpg", cfg, ai=True)
            if payload_copy.get("image_source") == "gemini":
                payload["prefetch"] = {
                    "style": payload_copy["style"],
                    "scene_path": payload_copy["scene_path"],
                    "facts": payload_copy.get("packaging_facts", ""),
                    "fidelity": payload_copy.get("fidelity"),
                    "at": db.now(),
                }
                if (payload["product"].get("variants") and "variant_states" not in payload
                        and not payload.get("variant_pages")):
                    pages = make_variant_pages(cfg, payload, draft_id, ai=True, conn=conn, reserve=1)
                    payload["variant_pages"] = pages
                    if pages:
                        payload["supporting"] = pages + [u for u in payload.get("supporting") or [] if u not in pages]
        except Exception as err:
            print(f"! prefetch for draft #{draft_id}: {err}", file=sys.stderr)
        payload["prefetch_tries"] = payload.get("prefetch_tries", 0) + 1
        payload["prefetch_at"] = db.now()
        db.set_payload(conn, draft_id, payload)
        usage.flush(conn, draft_id)
        print(f"draft #{draft_id}: prefetch ({'ok' if payload.get('prefetch') else 'failed'})")
        return draft_id
    return None


def auto_retry_fallbacks(cfg: dict, conn) -> int | None:
    """Queue ONE automatic 🔄 retry for a fallback image card from today once Gemini is no longer paused."""
    from babebasket import gemini_web

    ic = cfg.get("image", {})
    if gemini_web.paused() > 0 or ai_daily_left(cfg, conn) <= 0:
        return None
    max_retries = int(ic.get("auto_retry_max", 2))
    retry_minutes = float(ic.get("auto_retry_minutes", 20))
    today_start = berlin_midnight_utc()
    now_iso = db.now()
    now_dt = dt.datetime.fromisoformat(now_iso)
    for row in db.drafts(conn, "image_pending"):
        if row["created_at"] < today_start:
            continue
        payload = json.loads(row["payload"])
        if payload.get("image_source") != "fallback":
            continue
        message_id = payload.get("image_message_id")
        if not message_id:
            continue
        draft_id = row["id"]
        if ai_tries_left(cfg, conn, draft_id) <= 0:
            continue
        if payload.get("auto_retries", 0) >= max_retries:
            continue
        if auto_retry_at := payload.get("auto_retry_at"):
            if now_dt < dt.datetime.fromisoformat(auto_retry_at) + dt.timedelta(minutes=retry_minutes):
                continue
        if buttons.pending_note(conn, message_id, payload.get("note_seen")):
            continue
        st = buttons.state(conn, message_id)
        if not st or st.get("decision"):
            continue
        st["note"] = {"id": (st.get("note") or {}).get("id", 0) + 1, "kind": "retry", "text": ""}
        buttons._save(conn, message_id, st)
        payload["auto_retries"] = payload.get("auto_retries", 0) + 1
        payload["auto_retry_at"] = now_iso
        db.set_payload(conn, draft_id, payload)
        print(f"draft #{draft_id}: auto-retry queued ({payload['auto_retries']}/{max_retries})")
        return draft_id
    return None


def photo_set_command(message: dict, *, in_thread: bool = False) -> tuple[str, int | str | None] | None:
    text = (message.get("content") or "").strip()
    if NO_SUPPORTING.search(text):
        return "clear", None
    attachments = {"attachments": message.get("attachments")}
    if ADD_PHOTO.search(text) and (url := source_url(attachments)):
        return "attachment", url
    if match := SUPPORT_COMMAND.fullmatch(text):
        return ("gallery" if ADD_PHOTO.fullmatch(match[1]) else "remove"), int(match[2])
    if in_thread and (url := source_url(attachments)):
        return "attachment", url
    return None


def save_supporting_photo(draft_id: int, url: str) -> str | None:
    """Keep the owner's image locally so future cards can use it after the Discord link expires."""
    from hashlib import sha256

    attachment = sha256(url.split("?", 1)[0].encode()).hexdigest()[:16]
    path = DATA / "sources" / f"draft-{draft_id}-support-{attachment}.jpg"
    if not path.exists():
        photos = attachable_photos([url])
        if not photos:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(photos[0])
    return path.resolve().as_uri()


def picker_photo_waiting(picker: dict) -> bool:
    since = picker.get("photo_wait_since")
    return bool(since and not picker.get("photo_received")
                and dt.datetime.fromisoformat(db.now()) - dt.datetime.fromisoformat(since) < PHOTO_WAIT)


def receive_picker_photo(conn, draft_id: int, payload: dict, url: str, channel: str, message_id: str) -> bool:
    from babebasket import discord

    picker = payload["picker"]
    candidates = picker["candidates"]
    if len(candidates) >= MAX_POST_PHOTOS - 1:
        brief(conn, channel, picker["photo_prompt"], "Bảng ảnh đã đủ 9 ảnh rồi nha.")
        picker["photo_received"] = True
    else:
        local = save_supporting_photo(draft_id, url)
        if not local:
            brief(conn, channel, picker["photo_prompt"], "Ảnh này không mở được. Gửi lại ảnh khác nha.")
            return False
        selected = candidate_indexes(candidates, [local])
        if not selected:
            candidates.append({"url": local, "type": "owner", "source": "owner"})
        picker.update(photo_received=True, pending_owner=selected[0] if selected else len(candidates))
    picker["photo_message"] = message_id
    db.set_payload(conn, draft_id, payload)
    return True


def picker_selection(picker: dict, taps: set[str]) -> tuple[list[int], bool]:
    from babebasket import discord

    numbers = discord.PICKER_NUMBERS[:len(picker["candidates"])]
    numbered = sorted(taps.intersection([discord.PICKER_ZERO, *numbers]))
    if discord.PICKER_ZERO in taps:
        return [], False
    override = picker.get("override")
    if override and override["taps"] == numbered:
        return override["selected"], False
    if numbered:
        return [i for i, emoji in enumerate(numbers, 1) if emoji in taps], False
    return picker["default"], True


def update_picker(cfg: dict, conn, row, payload: dict, taps: set[str],
                  *, manual: list[int] | None = None) -> None:
    """Sync the visible attachments before allowing the approval check to continue."""
    from babebasket import discord, postimage

    picker = payload["picker"]
    candidates = picker["candidates"]
    picker.setdefault("default", picker["selected"])
    selected, automatic = picker_selection(picker, taps)
    old_override = picker.get("override")
    added = picker.get("pending_owner")
    numbers = discord.PICKER_NUMBERS[:len(candidates)]
    numbered = sorted(taps.intersection([discord.PICKER_ZERO, *numbers]))
    if (manual is not None or added is not None) and discord.PICKER_ZERO not in taps:
        # An upload or typed fallback is itself a selection until the owner changes their number taps.
        if manual is not None:
            selected = manual
        if added is not None:
            selected = sorted(set(selected) | {added})
        picker["override"] = {"taps": numbered, "selected": selected}
        automatic = False
    elif picker.get("override") and picker["override"]["taps"] != numbered:
        picker.pop("override")

    channel, image_id = discord.draft_channel(cfg, payload), payload["image_message_id"]
    urls = [candidates[i - 1]["url"] for i in selected]
    changed = urls != (payload.get("supporting") or [])
    refresh = (changed or manual is not None or added is not None or picker.get("dirty")
               or not picker.get("message_id") or picker.get("automatic") is not automatic)
    if refresh:
        photos = [next(iter(attachable_photos([photo["url"]])), None) for photo in candidates]
        sheet = postimage.render_picker_sheet(candidates, selected, photos)
        if changed:
            extra = [photos[i - 1] for i in selected]
            if any(photo is None for photo in extra):
                raise RuntimeError("a selected picker photo could not be downloaded")
            card = discord.build_image_card(row["id"], payload["product"], payload["image_source"],
                                            ai_tries_left(cfg, conn, row["id"]),
                                            payload.get("image_card_note", "\n".join(image_review_notes(payload))),
                                            supporting=urls,
                                            has_text=can_reletter(payload), attached=len(extra), picker=True,
                                            buttons=use_buttons(cfg, payload), **image_card_version(cfg, payload))
            discord.edit_image_card(channel, image_id, card, payload["image_path"], extra)
            payload.update(supporting=urls, supporting_attached=len(extra))
        # Keep the new attachment state if Discord needs a second attempt to update the picker.
        picker.update(selected=selected, automatic=automatic, dirty=True)
        picker.pop("pending_owner", None)
        db.set_payload(conn, row["id"], payload)
        picker["message_id"] = discord.write_photo_picker(channel, image_id, row["id"], selected, sheet,
                                                          message_id=picker.get("message_id"), automatic=automatic)
        picker.pop("dirty", None)
        db.set_payload(conn, row["id"], payload)
    elif old_override != picker.get("override"):
        db.set_payload(conn, row["id"], payload)
    seeded = picker.get("seeded")
    if seeded != len(candidates):
        reactions = numbers[seeded:] if seeded is not None else [*numbers, discord.PICKER_ZERO, discord.PHOTO]
        discord._react(channel, picker["message_id"], reactions)
        picker["seeded"] = len(candidates)
        db.set_payload(conn, row["id"], payload)


def sync_picker(cfg: dict, conn, row, payload: dict) -> set[str]:
    from babebasket import discord

    picker = payload["picker"]
    channel = discord.draft_channel(cfg, payload)
    taps = set()
    if message_id := picker.get("message_id"):
        emojis = [*discord.PICKER_NUMBERS[:len(picker["candidates"])], discord.PICKER_ZERO, discord.PHOTO]
        taps = discord.owner_taps(channel, message_id, emojis, cfg["discord"].get("owner_user_ids", []))
    if discord.PHOTO in taps and not picker.get("photo_prompt"):
        if len(picker["candidates"]) >= MAX_POST_PHOTOS - 1:
            prompt = discord.reply(channel, message_id, "Bảng ảnh đã đủ 9 ảnh rồi nha.")
            picker["photo_received"] = True
        else:
            location = "thread này" if payload.get("thread_id") else "kênh này"
            prompt = discord.reply(channel, message_id,
                                   f"📷 Kéo thả ảnh của bạn vào {location} (không cần Reply). "
                                   "Ảnh sẽ được thêm vào bảng ảnh.")
        picker.update(photo_prompt=prompt, photo_wait_since=db.now())
        db.set_payload(conn, row["id"], payload)
    update_picker(cfg, conn, row, payload, taps)
    return taps


def update_photo_set(cfg: dict, conn, row, payload: dict, messages: list[dict], picker_taps: set[str]) -> bool:
    """Handle photo-set replies in order. Retry the same replies if posting the replacement card fails."""
    from babebasket import discord

    in_thread = bool(payload.get("thread_id"))
    commands = [command for message in messages if (command := photo_set_command(message, in_thread=in_thread))]
    if not commands:
        return False
    channel = discord.draft_channel(cfg, payload)
    old_card = payload["image_message_id"]
    urls = payload.get("supporting") or []
    attached = payload.get("supporting_attached")
    if attached and attached != len(urls):  # older cards may have skipped a failed download
        urls = discord.card_image_urls(channel, old_card)[1:attached + 1]
    supporting = dict(enumerate(urls, start=2))
    next_number = len(urls) + 2
    gallery = payload["product"].get("gallery") or []
    changed = False
    for action, target in commands:
        if action == "clear":
            supporting.clear()
        elif action == "remove":
            if target == 1:
                brief(conn, channel, old_card, "Ảnh 1 là ảnh chính nên không bỏ được nha.")
                continue
            if target not in supporting or target > len(urls) + 1:
                brief(conn, channel, old_card, f"Bộ ảnh không có ảnh số {target} nha.")
                continue
            supporting.pop(target)
        else:
            if action == "gallery" and not 1 <= target <= len(gallery):
                brief(conn, channel, old_card, f"Shop không có ảnh số {target} nha.")
                continue
            if len(supporting) >= MAX_POST_PHOTOS - 1:
                brief(conn, channel, old_card, "Bộ ảnh đã đủ 10 ảnh rồi nha.")
                continue
            if action == "gallery":
                url = scene.small_jpg(gallery[target - 1], 1200)
            else:
                url = save_supporting_photo(row["id"], target)
            if not url:
                brief(conn, channel, old_card, "Ảnh này không mở được. Gửi lại ảnh khác nha.")
                continue
            supporting[next_number] = url
            next_number += 1
        changed = True
    if changed:
        if picker := payload.get("picker"):
            candidates = picker["candidates"].copy()
            for url in supporting.values():
                if candidate_indexes(candidates, [url]):
                    continue
                if len(candidates) >= MAX_POST_PHOTOS - 1:
                    brief(conn, channel, old_card, "Bảng ảnh đã đủ 9 ảnh rồi nha.")
                    db.set_payload(conn, row["id"], payload)
                    return True
                owner = url.startswith("file://")
                candidates.append({"url": url, "type": "owner" if owner else "other",
                                   "source": "owner" if owner else "shop"})
            picker["candidates"] = candidates
            update_picker(cfg, conn, row, payload, picker_taps,
                          manual=candidate_indexes(candidates, list(supporting.values())))
            db.set_payload(conn, row["id"], payload)
            return True
        updated = {**payload, "supporting": list(supporting.values())}
        notes = [f"📎 Đã cập nhật bộ ảnh: {len(supporting) + 1} ảnh.", *image_review_notes(payload)]
        new_card = upload_image_card(cfg, conn, row, updated, payload["image_path"], notes, require_all_photos=True)
        if new_card:
            brief(conn, channel, old_card, "📎 Thẻ này đã được thay. Bấm ✅ ở thẻ ảnh mới nha.")
            return True
        brief(conn, channel, old_card, "Có ảnh phụ chưa tải được. Bạn thử chọn ảnh lại nha.")
    db.set_payload(conn, row["id"], payload)  # remember the reply even when it changed nothing
    return True


WAITING = ("pending", "image_pending")


def expire_stale(cfg: dict, conn, *, now: str | None = None) -> list[int]:
    """Close drafts that waited longer than [discord] expire_after_days without a decision (0 or unset = off).
    Old cards stay on Discord but are no longer polled, so the per-minute check stays under the rate limit."""
    days = cfg.get("discord", {}).get("expire_after_days", 0)
    if not days:
        return []
    current = dt.datetime.fromisoformat(now or db.now())
    cutoff = (current - dt.timedelta(days=days)).isoformat(timespec="seconds")
    expired = []
    for status in WAITING:
        for row in db.drafts(conn, status):
            if row["created_at"] >= cutoff:
                continue
            payload = json.loads(row["payload"])
            payload["closed_reason"] = f"expired: no decision within {days} days"
            db.set_status(conn, row["id"], "expired", decided_at=current.isoformat(timespec="seconds"),
                          payload=json.dumps(payload, ensure_ascii=False))
            archive_draft_thread(payload)
            expired.append(row["id"])
    expired.sort()
    if expired:
        print(f"expired {len(expired)} waiting draft(s) older than {days} days: {expired}")
    return expired


def archive_draft_thread(payload: dict) -> None:
    from babebasket import discord

    if thread_id := payload.get("thread_id"):
        try:
            discord.archive_thread(thread_id)
        except Exception as err:
            print(f"! archive Discord thread {thread_id}: {err}", file=sys.stderr)


def cmd_check_images(cfg: dict, conn, *, photo_replies: set[str] | None = None) -> None:
    from babebasket import discord

    owners = cfg["discord"].get("owner_user_ids", [])
    discord.BUTTON_TAPS = buttons.emoji_taps(conn)
    waiting = db.drafts(conn, "image_pending")
    if photo_replies is None and any((json.loads(row["payload"]).get("picker") or {}).get("photo_prompt")
                                     for row in waiting):
        photo_replies = cmd_source_replies(cfg, conn)
        waiting = db.drafts(conn, "image_pending")
    for row in waiting:
        payload = json.loads(row["payload"])
        channel = discord.draft_channel(cfg, payload)
        in_thread = bool(payload.get("thread_id"))
        message_id = payload.get("image_message_id")
        if not message_id:
            continue
        try:
            unposted = payload.get("unposted_image")
            if unposted:  # an edited image was made but its card failed to post: send it now
                text = unposted.get("text", "")
                send_image_card(cfg, conn, row, payload, ai=not text, feedback=unposted.get("feedback", ""), text=text)
                continue
            picker = payload.get("picker")
            picker_taps = sync_picker(cfg, conn, row, payload) if picker else set()
            taps = discord.image_taps(channel, message_id, owners)
            decision = discord.image_decision(taps)
            ignored = photo_replies or set()
            if picker and picker.get("photo_message"):
                ignored = ignored | {picker["photo_message"]}
            # Main-channel drafts retain the single-waiting-card rule for plain messages.
            notes = discord.read_image_feedback(channel, message_id, owners, after=payload.get("feedback_seen"),
                                                accept_plain=in_thread or len(waiting) == 1,
                                                also=tuple(i for i in (row["discord_message_id"],) if i),
                                                ignore=ignored, in_thread=in_thread)
            if notes["last_id"]:
                payload["feedback_seen"] = notes["last_id"]
            feedback = notes["text"]
            retry_tap = False
            variant_note = None
            if note := buttons.pending_note(conn, message_id, payload.get("note_seen")):
                if note["kind"] in ("vretry", "vedit"):
                    variant_note = note
                else:
                    retry_tap = note["kind"] == "retry"   # 🔄: ask the AI again for the same scene, no note
                    feedback = " / ".join(t for t in (feedback, note["text"]) if t)
                    if note["kind"] == "text":
                        taps = taps | {discord.TEXT}
                payload["note_seen"] = buttons.note_key(message_id, note)
                db.set_payload(conn, row["id"], payload)
            if decision != "reject" and update_photo_set(cfg, conn, row, payload, notes["messages"], picker_taps):
                continue
            if notes["last_id"]:
                db.set_payload(conn, row["id"], payload)
            if notes["unreadable"] and decision != "reject":
                discord.reply(channel, message_id,
                              "⚠️ I can't read your reply: turn on **Message Content Intent** for the bot "
                              "(Discord Developer Portal → Bot → Privileged Gateway Intents), then reply again.")
            if decision == "reject":
                db.set_status(conn, row["id"], "rejected", decided_at=db.now())
                try:
                    brief(conn, channel, message_id, f"❌ Draft #{row['id']} dropped.")
                finally:
                    archive_draft_thread(payload)
            elif variant_note:
                page_num = variant_note["page"]
                v_feedback = variant_note.get("text", "")
                if ai_daily_left(cfg, conn) > 0:
                    decision = f"variant {page_num} {'edit' if v_feedback else 'retry'}"
                    brief(conn, channel, message_id,
                          f"✏️ Đã nhận ghi chú sửa Trang {page_num}. ⏳ Đang vẽ lại Trang {page_num}, "
                          "khoảng 1–3 phút nữa thẻ ảnh mới sẽ hiện ngay dưới đây."
                          if v_feedback else
                          f"🔄 Đã nhận. ⏳ Đang vẽ lại Trang {page_num}, khoảng 1–3 phút nữa "
                          "thẻ ảnh mới sẽ hiện ngay dưới đây.")
                    regenerate_variant_page(cfg, conn, row, payload, page_num, feedback=v_feedback)
                else:
                    decision = "variant edit refused"
                    brief(conn, channel, message_id,
                          "⚠️ Đã hết lượt vẽ ảnh AI hôm nay (xem [image] max_per_day trong config.toml). Bấm ✅ hoặc ❌.")
            elif feedback and discord.TEXT in taps:  # 🔤 + reply: new words on the same scene, no AI call
                decision = "text"
                send_image_card(cfg, conn, row, payload, ai=False, text=feedback)
            elif feedback or retry_tap:  # a written edit wins over ✅: make the image again as asked
                if ai_tries_left(cfg, conn, row["id"]) > 0:
                    decision = "edit"
                    brief(conn, channel, message_id,
                          "🔄 Đã nhận. ⏳ Đang thử vẽ lại ảnh AI, khoảng 1–3 phút nữa ảnh mới sẽ hiện ngay dưới đây."
                          if retry_tap and not feedback else
                          "✏️ Đã nhận ghi chú. ⏳ Đang sửa ảnh, khoảng 1 phút nữa "
                          "ảnh mới sẽ hiện ngay dưới đây.")
                    send_image_card(cfg, conn, row, payload, ai=True, feedback=feedback)
                else:
                    decision = "edit refused"
                    brief(conn, channel, message_id,
                                  "⚠️ No edits left for this post (see [image] in config.toml). Tap ✅ or ❌.")
            elif decision == "accept":
                if picker and picker_photo_waiting(picker):
                    continue
                failed = failed_variant_pages(payload)
                if failed:
                    failed_urls = {s["url"] for s in variant_states(payload) if s.get("status") == "failed" and s.get("url")}
                    if failed_urls and payload.get("supporting"):
                        payload["supporting"] = [u for u in payload["supporting"] if u not in failed_urls]
                skipped = f" (bỏ qua Trang {', '.join(str(p) for p in failed)} chưa vẽ được)" if failed else ""
                if schedule.enabled(cfg):
                    slot = schedule.next_slot(cfg, conn)
                    payload["publish_at"] = slot.isoformat(timespec="seconds")
                    db.set_payload(conn, row["id"], payload)
                    db.set_status(conn, row["id"], "ready", decided_at=db.now())
                    brief(conn, channel, message_id,
                                  f"✅ Ảnh draft #{row['id']} đã duyệt{skipped}. 📦 Đã vào kho chuẩn bị đăng, "
                                  f"dự kiến đăng lúc {schedule.local_label(slot)}.")
                else:
                    if failed:
                        db.set_payload(conn, row["id"], payload)
                    db.set_status(conn, row["id"], "ready", decided_at=db.now())
                    msg = (f"✅ Ảnh draft #{row['id']} đã duyệt{skipped}. Đã đưa vào hàng chờ đăng."
                           if skipped else f"✅ Image for draft #{row['id']} approved. Queued for posting.")
                    brief(conn, channel, message_id, msg)
            elif decision == "edit" and payload.get("edit_hint_for") != message_id:  # ✏️ tapped, no reply yet
                payload["edit_hint_for"] = message_id
                db.set_payload(conn, row["id"], payload)
                hint = ("✏️ Gõ vào thread này điều bạn muốn sửa, ví dụ “sản phẩm to hơn, nền sáng hơn”."
                        if in_thread else
                        '✏️ Reply to the image card with what to change, e.g. "sản phẩm to hơn, nền sáng hơn".')
                brief(conn, channel, message_id, hint)
            elif decision == "text" and payload.get("edit_hint_for") != message_id:  # 🔤 tapped, no reply yet
                payload["edit_hint_for"] = message_id
                db.set_payload(conn, row["id"], payload)
                if can_reletter(payload):
                    prompt = "Gõ chữ mới vào thread" if in_thread else "Reply thẻ ảnh bằng chữ mới"
                    brief(conn, channel, message_id, f"🔤 {prompt}: dòng 1 là tiêu đề, các dòng sau "
                                                      "là các ý (tối đa 3). Chỉ 1 dòng thì chỉ đổi tiêu đề.")
                else:
                    brief(conn, channel, message_id, discord.TEXT_STYLE_NOTICE)
            else:
                continue
        except Exception as err:
            print(f"! image decision for draft #{row['id']}: {err}", file=sys.stderr)
            continue
        print(f"draft #{row['id']}: image {decision}")


MAX_PUBLISH_ATTEMPTS = 3


def cmd_publish(cfg: dict, conn) -> None:
    """Post drafts whose caption and image were both approved ('ready'). One failure never blocks the others."""
    enabled = [name for name in ("threads", "instagram", "facebook") if cfg.get(name, {}).get("enabled")]
    if not enabled:
        return
    db_path = conn.execute("PRAGMA database_list").fetchone()["file"]
    if not db_path:  # in-memory database
        _publish_ready(cfg, conn, enabled)
        return
    # The scheduled check and a manual publish can otherwise pick up the same ready draft.
    with Path(db_path + ".publish.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        _publish_ready(cfg, conn, enabled)


def cmd_queue(conn) -> None:
    """Report approved posts: waiting for their image, or in the publish queue with their slot."""
    rows = {s: db.drafts(conn, s) for s in ("approved", "image_pending", "ready")}
    print(f"caption approved, image not made yet: {len(rows['approved'])}")
    print(f"image made, waiting for image approval: {len(rows['image_pending'])}")
    print(f"approved and waiting to be published: {len(rows['ready'])}")
    for row in sorted(rows["ready"], key=lambda r: json.loads(r["payload"]).get("publish_at") or ""):
        slot = json.loads(row["payload"]).get("publish_at")
        print(f"  draft #{row['id']}: " + (schedule.local_label(dt.datetime.fromisoformat(slot)) if slot else "now"))


def warn_once_a_day(cfg: dict, conn, key: str, text: str) -> None:
    """A Discord warning at most once a day per key (problems that repeat every minute must not spam)."""
    from babebasket import coupons, discord

    today = dt.date.today().isoformat()
    if coupons._kv(conn, f"warned_{key}") == today:
        return
    try:
        discord._call("POST", f"/channels/{cfg['discord']['channel_id']}/messages",
                      {"content": text[:1900], "allowed_mentions": {"parse": []}})
        coupons._kv(conn, f"warned_{key}", today)
    except Exception as err:
        print(f"! warning not sent: {err}", file=sys.stderr)


def send_publish_confirmation(cfg: dict, conn, row, payload: dict) -> None:
    """Retry Discord delivery independently of publishing and keep the summary receipt."""
    from babebasket import discord

    draft_id, card = row["id"], row["discord_message_id"]
    posted_channel = cfg["discord"].get("posted_channel_id")
    if not posted_channel:
        return
    summary_sent = False
    try:
        if not payload.get("posted_message_id"):
            payload["posted_message_id"] = discord.post_publish_summary(
                posted_channel, draft_id, row["chosen_caption"] or 1, payload, payload["publish_confirmation"],
                nonce=f"p-{card or draft_id}")
            db.set_payload(conn, draft_id, payload)
            summary_sent = True
        if card:
            result = "⚠️ Có nền tảng lỗi" if row["status"] == "publish_failed" else "✅ Đã đăng"
            discord.reply(card_channel(cfg, payload), card, f"{result} — xem <#{posted_channel}>",
                          nonce=f"r-{card}")
    except (Exception, SystemExit) as err:
        print(f"! publish confirmation for draft #{draft_id}: {err}", file=sys.stderr)
        return
    finally:
        if summary_sent:
            archive_draft_thread(payload)
    payload.pop("publish_confirmation")
    db.set_payload(conn, draft_id, payload)


def info_comment(cfg: dict, conn, draft_id: int, platform: str, payload: dict, post: dict) -> str:
    """Comment the product facts (image labels + pack size) under the new post, once; a failure never touches it."""
    from babebasket import meta, threads

    text = llm.product_info(payload.get("draft") or {}, payload.get("product") or {})
    if not text:
        return "💬 Không có thông tin sản phẩm để bình luận."
    try:
        if platform == "threads":
            post["info_comment"] = threads.reply(post["id"], text)["id"]
        else:
            version = cfg.get("meta", {}).get("graph_version", meta.DEFAULT_GRAPH_VERSION)
            post["info_comment"] = meta.facebook_comment(post["id"], text, graph_version=version)["id"]
        note = "💬 Đã bình luận thông tin sản phẩm dưới bài."
    except (Exception, SystemExit) as err:  # not retried: a lost answer could mean a double comment
        post["info_comment_error"] = " ".join(str(err).split())[:200]
        note = f"⚠️ Chưa bình luận được thông tin sản phẩm: {post['info_comment_error'][:150]}"
        print(f"! draft #{draft_id} {platform} info comment failed: {err}", file=sys.stderr)
    db.set_payload(conn, draft_id, payload)
    return note


def _publish_ready(cfg: dict, conn, enabled: list[str]) -> None:
    from babebasket import discord, meta, threads

    posted_channel = cfg["discord"].get("posted_channel_id")
    if posted_channel:
        pending = conn.execute(
            "SELECT * FROM drafts WHERE status IN ('published', 'publish_failed') "
            "AND json_type(payload, '$.publish_confirmation') = 'array' ORDER BY id"
        ).fetchall()
        for row in pending:
            send_publish_confirmation(cfg, conn, row, json.loads(row["payload"]))
    graph_version = cfg.get("meta", {}).get("graph_version", meta.DEFAULT_GRAPH_VERSION)
    meta_options = {"graph_version": graph_version} if graph_version != meta.DEFAULT_GRAPH_VERSION else {}
    platforms = {
        "threads": ("Threads", "🧵", threads.MAX_CHARS, threads.publish),
        "instagram": ("Instagram", "📸", meta.INSTAGRAM_MAX_CHARS, partial(meta.instagram_publish, **meta_options)),
        "facebook": ("Facebook", "📘", meta.FACEBOOK_MAX_CHARS, partial(meta.facebook_publish, **meta_options)),
    }
    if "threads" in enabled:
        try:
            if threads.maybe_refresh():
                print("threads token refreshed")
        except (Exception, SystemExit) as err:  # also isolate missing Threads configuration
            print(f"! threads token refresh failed: {err}", file=sys.stderr)
    if "instagram" in enabled:
        try:
            if meta.maybe_refresh_instagram(graph_version):
                print("instagram token refreshed")
        except (Exception, SystemExit) as err:  # the current token keeps working until it expires
            print(f"! instagram token refresh failed: {err}", file=sys.stderr)
            warn_once_a_day(cfg, conn, "instagram_refresh", f"⚠️ Không gia hạn được token Instagram: {str(err)[:300]}")

    scheduled_now = False
    for row in db.drafts(conn, "ready"):
        draft_id = row["id"]
        card = row["discord_message_id"]
        payload = json.loads(row["payload"])
        if not schedule.due(payload):
            continue  # waiting in the queue for its random slot
        if payload.get("publish_at"):
            if scheduled_now or not schedule.gap_passed(cfg, conn):
                continue  # overdue posts still go out one at a time, at least min gap apart
            scheduled_now = True
        channel = discord.draft_channel(cfg, payload)
        progress_card = payload.get("image_message_id") if payload.get("thread_id") else card
        posted = payload.setdefault("posted", {})
        if "threads" in payload:
            posted.setdefault("threads", payload["threads"])
        attempts = payload.setdefault("publish_attempts", {})
        if isinstance(attempts, int):
            attempts = payload["publish_attempts"] = {"threads": attempts}
        gave_up = payload.setdefault("gave_up", [])
        if attempts.get("threads", 0) >= MAX_PUBLISH_ATTEMPTS and "threads" not in posted and "threads" not in gave_up:
            gave_up.append("threads")
        captions = payload["draft"].get("captions", [])
        idx = (row["chosen_caption"] or 1) - 1
        text = captions[idx]["text"] if 0 <= idx < len(captions) else ""
        image_loaded, image_url, image_error = False, None, None
        for platform in enabled:
            if platform in posted or platform in gave_up:
                continue
            label, emoji, limit, publish = platforms[platform]
            try:
                if not text or len(text) > limit:
                    # Rechecking the same caption cannot make it fit this platform.
                    gave_up.append(platform)
                    reason = f"caption trống hoặc vượt {limit} ký tự ({len(text)} ký tự)"
                    raise ValueError(reason)
                if not image_loaded:
                    image_loaded = True
                    try:
                        if payload.get("supporting_attached"):  # every photo lives on the approved card
                            urls = discord.card_image_urls(channel, payload["image_message_id"])
                            if payload.get("picker") and len(urls) != payload["supporting_attached"] + 1:
                                raise RuntimeError("Discord chưa trả đủ ảnh trên thẻ đã duyệt")
                            image_url, extra_images = (urls[0] if urls else None), urls[1:]
                        else:
                            image_url = discord.card_image_url(channel, payload.get("image_message_id") or card)
                            extra_images = [u for u in payload.get("supporting") or [] if not u.startswith("file://")]
                    except Exception as err:
                        image_error = err
                if image_error:
                    raise image_error
                post = publish(text, image_url, extra_images=extra_images or None)
            except (Exception, SystemExit) as err:
                attempts[platform] = attempts.get(platform, 0) + 1
                if attempts[platform] >= MAX_PUBLISH_ATTEMPTS and platform not in gave_up:
                    gave_up.append(platform)
                note = ("dừng đăng" if platform in gave_up else
                        f"sẽ thử lại ({attempts[platform]}/{MAX_PUBLISH_ATTEMPTS})")
                reply = f"⚠️ Draft #{draft_id} {label} lỗi, {note}: {str(err)[:300]}"
                if posted_channel and platform in gave_up:
                    payload.setdefault("publish_errors", {})[platform] = " ".join(str(err).split())[:150]
                db.set_payload(conn, draft_id, payload)
                print(f"! draft #{draft_id} {label} publish failed ({attempts[platform]}): {err}", file=sys.stderr)
            else:
                posted[platform] = {**post, "published_at": db.now()}
                if image_url and posted_channel:
                    payload["published_image_url"] = image_url
                link = post["permalink"] or "chưa lấy được link"
                reply = f"{emoji} Đã đăng draft #{draft_id} lên {label}: {link}"
                db.set_payload(conn, draft_id, payload)  # saved before the reply: the post itself is live
                if platform in ("threads", "facebook") and cfg.get(platform, {}).get("info_comment"):
                    reply += "\n" + info_comment(cfg, conn, draft_id, platform, payload, posted[platform])
                print(f"draft #{draft_id}: published on {label} {post['permalink']}")
            try:
                discord.reply(channel, progress_card, reply)
            except (Exception, SystemExit) as err:
                print(f"! reply for draft #{draft_id}: {err}", file=sys.stderr)
        status = "ready"
        if all(platform in posted or platform in gave_up for platform in enabled):
            complete = all(platform in posted for platform in enabled) if payload.get("thread_id") else bool(posted)
            status = "published" if complete else "publish_failed"
            if posted_channel and not payload.get("posted_message_id"):
                payload.setdefault("publish_confirmation", enabled)
        db.set_status(conn, draft_id, status, payload=json.dumps(payload, ensure_ascii=False))
        if scheduled_now and payload.get("publish_at") and posted:
            schedule.mark_done(conn)
        if status != "ready":
            if posted_channel and payload.get("publish_confirmation"):
                send_publish_confirmation(cfg, conn, {**row, "status": status}, payload)
            elif not posted_channel:
                archive_draft_thread(payload)


def rossmann_product(page_path, ean: str | None) -> dict:
    """A product row from a Rossmann category page saved to disk (no network)."""
    rows = rossmann.parse_page(Path(page_path).read_text(), db.now())
    if not rows:
        raise SystemExit(f"no products found in {page_path}")
    if ean is None:
        return rows[0]
    for row in rows:
        if row["product_id"] == ean:
            return row
    raise SystemExit(f"EAN {ean} not in {page_path}; found: {', '.join(r['product_id'] for r in rows)}")


def cmd_try(cfg: dict, store: str, product_id: str, image: bool = False, page: str | None = None) -> None:
    """One product end to end, printed. Needs OPENROUTER_API_KEY; does not touch Discord or the DB."""
    if store == "rossmann":
        product = rossmann_product(page or "rossmann_probe/category.html", None if product_id == "first" else product_id)
        payload = make_draft(product, cfg)
        print(json.dumps({k: payload[k] for k in ("product", "quote", "draft", "warnings")}, ensure_ascii=False, indent=1))
        if image:
            path = build_image(payload, DATA / "images" / f"try-{product['product_id']}.jpg", cfg)
            print(f"image ({payload.get('image_source', 'none')}): {path}")
        return
    if store != "dm":
        raise SystemExit("try supports dm and rossmann")
    from babebasket.http import request_json

    raw = request_json(dm.DETAIL_URL.format(dan=product_id))
    rating = request_json(dm.RATINGS_URL.format(ids=product_id))[0]
    product = {
        "store": "dm",
        "product_id": product_id,
        "brand": raw.get("brand", {}).get("name", ""),
        "name": raw.get("title", {}).get("headline", ""),
        "price_eur": dm.parse_price(raw.get("price", {}).get("price", {}).get("current", {}).get("value", "")),
        "rating": rating["ratingAvg"],
        "review_count": rating["ratingCount"],
        "categories": "",
        "image_url": "",
        "product_url": dm.SITE + raw.get("self", ""),
    }
    payload = make_draft(product, cfg)
    print(json.dumps({k: payload[k] for k in ("product", "quote", "draft", "warnings")}, ensure_ascii=False, indent=1))
    if image:
        if scene.resolve_style(cfg.get("image", {})) == "k4":
            _, payload["evidence"] = plan_photos(payload, cfg)
        path = build_image(payload, DATA / "images" / f"try-{product_id}.jpg", cfg)
        print(f"image ({payload.get('image_source', 'none')}): {path}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="babebasket", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc_ = sub.add_parser("scrape")
    sc_.add_argument("--store", choices=["dm", "rossmann"], help="only this store")
    sub.add_parser("shortlist")
    d = sub.add_parser("draft")
    d.add_argument("--limit", type=int)
    sub.add_parser("post")
    sub.add_parser("check")
    sub.add_parser("publish")
    sub.add_parser("queue")
    sub.add_parser("bot", help="answer taps on review-card buttons (runs all the time: com.babebasket.bot)")
    sub.add_parser("forum-setup", help="add the status tags and guide text to [discord] forum_channel_id")
    sub.add_parser("wish-panel", help="post the pinned 🔎 product-request post in the review forum")
    cs = sub.add_parser("costs", help="what OpenRouter calls cost, per stage and draft")
    cs.add_argument("--days", type=int, default=7)
    dl = sub.add_parser("daily")
    dl.add_argument("--store", choices=["dm", "rossmann"], help="scrape only this store")
    nt = sub.add_parser("notify", help="post a message to the approval channel")
    nt.add_argument("text")
    t = sub.add_parser("try")
    t.add_argument("store")
    t.add_argument("product_id")
    t.add_argument("--image", action="store_true", help="also render the post image to data/images/")
    t.add_argument("--page", help="rossmann: saved category page (default rossmann_probe/category.html)")
    sub.add_parser("gemini-login", help="open Chrome on the Gemini bot profile to sign in by hand")
    fs = sub.add_parser("facebook-setup", help="save the Facebook Page token from META_USER_TOKEN in .env")
    fs.add_argument("--page", default="", help="part of the Page name when the account manages several Pages")
    gt = sub.add_parser("gemini-test", help="one Gemini-in-Chrome scene from a local packshot, no DB/Discord")
    gt.add_argument("image")
    gt.add_argument("--name", default="the product in the attached image")
    gt.add_argument("--out", default=str(DATA / "images" / "gemini-test.jpg"))
    args = ap.parse_args(argv)

    if args.cmd == "facebook-setup":
        from babebasket import meta

        version = config.load().get("meta", {}).get("graph_version", meta.DEFAULT_GRAPH_VERSION)
        info = meta.facebook_setup(args.page, version)
        print(f"Facebook Page saved: {info['name']} ({info['page_id']}), never expires: {info['never_expires']}, "
              f"tasks: {info['tasks']}. You can now delete META_USER_TOKEN from .env.")
        return 0
    if args.cmd == "gemini-login":
        from babebasket import gemini_web

        gemini_web.login()
        return 0
    cfg = config.load()
    globals()["NOTICE_TTL"] = int(cfg.get("discord", {}).get("notice_ttl_seconds", NOTICE_TTL))
    if args.cmd == "gemini-test":
        from babebasket import scene

        image_cfg = {**cfg.get("image", {}), "backend": "gemini_web", "enabled": True}
        img = scene.generate(Path(args.image).read_bytes(), {"brand": "", "name": args.name},
                             {**cfg, "image": image_cfg})
        if not img:
            print("no image (see the gemini_web line above)", file=sys.stderr)
            return 1
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(img)
        print(f"image: {out} ({len(img)} bytes)")
        return 0
    if args.cmd == "notify":
        from babebasket import discord

        discord._call("POST", f"/channels/{cfg['discord']['channel_id']}/messages",
                      {"content": args.text.replace("\\n", "\n")[:1900], "allowed_mentions": {"parse": []}})
        return 0
    if args.cmd == "bot":
        from babebasket import bot

        bot.run()
        return 0
    if args.cmd == "try":
        cmd_try(cfg, args.store, args.product_id, args.image, args.page)
        return 0
    if args.cmd == "wish-panel":
        print(f"wish post: {wish_panel(cfg)} -> put it in config.toml as [discord] wish_thread_id")
        return 0
    conn = db.connect()
    stores = (args.store,) if getattr(args, "store", None) else ("dm", "rossmann")
    if args.cmd == "scrape":
        cmd_scrape(cfg, conn, stores)
    elif args.cmd == "shortlist":
        cmd_shortlist(cfg, conn)
    elif args.cmd == "draft":
        cmd_draft(cfg, conn, args.limit)
    elif args.cmd == "post":
        cmd_post(cfg, conn)
    elif args.cmd == "check":
        run_coupons(cfg, conn)        # new screenshots/notes in #coupons
        photo_replies = set()
        try:
            photo_replies = cmd_source_replies(cfg, conn)
        except Exception as err:
            print(f"! source photos: {err}", file=sys.stderr)
        expire_stale(cfg, conn)       # stop polling cards nobody decided on
        cmd_check(cfg, conn)          # caption cards
        cmd_check_images(cfg, conn, photo_replies=photo_replies)
        cmd_images(cfg, conn)         # make images for newly approved captions
        try:
            if cmd_refill(cfg, conn):     # a ❌ today: draft a replacement so the day still has per_day posts
                cmd_post(cfg, conn)
        except Exception as err:
            print(f"! refill: {err}", file=sys.stderr)
        try:                              # 🔎 products the owner asked for herself
            wishes.offer(conn, cfg, berlin_midnight_utc())
            if wishes.make_chosen(conn, cfg, make_draft):
                cmd_post(cfg, conn)
        except Exception as err:
            print(f"! wishes: {err}", file=sys.stderr)
        try:                              # 🔁 old published posts offered for reposting
            berlin_now = dt.datetime.now(schedule.TZ)
            if not daily_running() and (berlin_now.hour >= 8 or repost.fresh_drafts_today(conn, berlin_now) > 0):
                repost.refresh_stats(conn, cfg)
                from babebasket import coupons

                repost.offer(conn, cfg, now=berlin_now, to_overview=bool(coupons._kv(conn, "dashboard_post")))
            if repost.make_chosen(conn, cfg, make_draft):
                cmd_post(cfg, conn)
        except Exception as err:
            print(f"! repost: {err}", file=sys.stderr)
        cmd_publish(cfg, conn)
        for step in (sweep_notices, partial(sync_forum, cfg), partial(update_dashboard, cfg),
                     partial(prefetch_images, cfg), partial(auto_retry_fallbacks, cfg)):
            try:  # tidy-up only: never fail the run
                step(conn)
            except Exception as err:
                print(f"! {getattr(step, 'func', step).__name__}: {err}", file=sys.stderr)
    elif args.cmd == "publish":
        cmd_publish(cfg, conn)
    elif args.cmd == "forum-setup":
        from babebasket import discord

        if not forum_id(cfg):
            raise SystemExit("Set [discord] forum_channel_id in config.toml first")
        for name, tag in discord.forum_setup(forum_id(cfg), forum_shortcuts(
                coupons._kv(conn, "dashboard_post"), cfg["discord"].get("wish_thread_id"))).items():
            print(f"tag {name}: {tag}")
        update_dashboard(cfg, conn)
    elif args.cmd == "queue":
        cmd_queue(conn)
    elif args.cmd == "costs":
        print(usage.report(conn, args.days))
    elif args.cmd == "daily":
        run_coupons(cfg, conn)
        cmd_scrape(cfg, conn, stores)
        cmd_draft(cfg, conn, None)
        cmd_post(cfg, conn)
    return 0
