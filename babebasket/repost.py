"""Repost pool ("đăng lại bài cũ"): daily suggestions to recycle old published posts.

Published drafts stay in the `drafts` table. Once per Berlin day, `offer()` picks up to
`[repost] per_day` (default 3; raised up to 5 when today's fresh shortlist has fewer than 3 drafts)
old published products that are still sellable today and posts one small suggestion card per product
with "🔁 Đăng lại" and "Bỏ qua" buttons.

Tapping "🔁 Đăng lại" marks the suggestion `chosen` (idempotently); the next `check` drafts a fresh
post (`make_chosen`) with `repost_of=<old draft id>` in its payload so it goes through the normal
caption/image approval flow. Tapping "Bỏ qua" marks it `skipped` for `[repost] cooldown_days`.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3
import sys
from typing import Callable

from babebasket import catalog, coupons, db, schedule, shortlist

DEFAULTS = {
    "enabled": True,
    "per_day": 3,
    "min_days": 30,
    "cooldown_days": 90,
    "share": 0,               # >0: reposts are about this share of everything offered today (0.33 = one in three)
    "max_per_day": 4,         # the overview post has room for 4 suggestion rows
    "hot_weight": 2.0,        # how strongly Threads engagement lifts a product in the ranking
    "stats_min_hours": 24,    # read a post's numbers only after it is this old
    "stats_refresh_hours": 22,
    "stats_per_run": 10,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS reposts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    store TEXT NOT NULL,
    product_id TEXT NOT NULL,
    source_draft_id INTEGER NOT NULL,
    last_published_at TEXT NOT NULL,
    product TEXT NOT NULL,
    -- offered -> chosen -> drafting -> done | skipped | failed
    status TEXT NOT NULL DEFAULT 'offered',
    message_id TEXT,
    draft_id INTEGER,
    decided_at TEXT,
    claimed_at TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS post_stats (
    draft_id INTEGER PRIMARY KEY,
    views INTEGER NOT NULL DEFAULT 0,
    likes INTEGER NOT NULL DEFAULT 0,
    replies INTEGER NOT NULL DEFAULT 0,
    reposts INTEGER NOT NULL DEFAULT 0,
    quotes INTEGER NOT NULL DEFAULT 0,
    fetched_at TEXT NOT NULL
);
"""

STALE_MINUTES = 15
KV_OFFERED_DAY = "repost_offered_day"
KV_THREAD = "repost_thread"


def setup(conn: sqlite3.Connection) -> None:
    coupons.ensure(conn)
    conn.executescript(SCHEMA)


def _cfg(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("repost") or {})}


def _as_utc(value: dt.datetime | str | None = None) -> dt.datetime:
    if value is None:
        return dt.datetime.now(dt.timezone.utc)
    if isinstance(value, str):
        value = dt.datetime.fromisoformat(value)
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def _iso(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def format_ddmm(ts: str | None) -> str:
    if not ts:
        return "?"
    try:
        return _as_utc(ts).astimezone(schedule.TZ).strftime("%d/%m")
    except ValueError:
        return "?"


def card_note(payload: dict) -> str | None:
    """Note shown on the caption card when a draft is a repost of an older published post."""
    old_id = payload.get("repost_of")
    if not old_id:
        return None
    ddmm = format_ddmm(payload.get("repost_last_published_at"))
    return f"Đăng lại bài #{old_id} (đăng lần cuối {ddmm})"


def _published_at(row: sqlite3.Row, payload: dict) -> dt.datetime:
    stamps = []
    for info in (payload.get("posted") or {}).values():
        if isinstance(info, dict) and info.get("published_at"):
            try:
                stamps.append(_as_utc(info["published_at"]))
            except ValueError:
                pass
    if stamps:
        return max(stamps)
    for col in ("decided_at", "created_at"):
        if row[col]:
            try:
                return _as_utc(row[col])
            except ValueError:
                pass
    return _as_utc(None)


def engagement(stats: dict | None) -> float:
    """One number for "how hot was this post": likes and conversation count far more than views."""
    if not stats:
        return 0.0
    return (stats.get("views", 0) / 100 + 3 * stats.get("likes", 0)
            + 5 * (stats.get("replies", 0) + stats.get("reposts", 0) + stats.get("quotes", 0)))


def _stats_map(conn: sqlite3.Connection) -> dict[int, dict]:
    return {r["draft_id"]: dict(r) for r in conn.execute("SELECT * FROM post_stats").fetchall()}


def stats_line(stats: dict | None) -> str:
    if not stats or not engagement(stats):
        return ""
    return (f"🔥 {stats.get('views', 0)} lượt xem · {stats.get('likes', 0)}❤ · "
            f"{stats.get('replies', 0) + stats.get('reposts', 0) + stats.get('quotes', 0)}💬")


def refresh_stats(conn: sqlite3.Connection, cfg: dict, fetch=None, now: dt.datetime | str | None = None) -> int:
    """Read the Threads numbers of published posts (oldest reading first, a few per run). Returns how many were read."""
    setup(conn)
    rcfg = _cfg(cfg)
    now_utc = _as_utc(now)
    if fetch is None:
        from babebasket import threads

        fetch = threads.insights
    min_age = now_utc - dt.timedelta(hours=float(rcfg["stats_min_hours"]))
    stale = _iso(now_utc - dt.timedelta(hours=float(rcfg["stats_refresh_hours"])))
    rows = conn.execute(
        "SELECT d.id, d.created_at, d.decided_at, d.payload FROM drafts d LEFT JOIN post_stats s ON s.draft_id = d.id "
        "WHERE d.status = 'published' AND (s.fetched_at IS NULL OR s.fetched_at < ?) "
        "ORDER BY coalesce(s.fetched_at, ''), d.id DESC", (stale,)).fetchall()
    read = errors = 0
    for row in rows:
        if read >= int(rcfg["stats_per_run"]) or errors >= 3:
            break
        try:
            payload = json.loads(row["payload"])
        except (ValueError, TypeError):
            continue
        media = ((payload.get("posted") or {}).get("threads") or {}).get("id")
        if not media or _published_at(row, payload) > min_age:
            continue
        try:
            got = fetch(str(media))
        except Exception as err:  # deleted post or no permission: look again tomorrow
            print(f"! stats #{row['id']}: {str(err)[:120]}", file=sys.stderr)
            got = {}
            errors += 1
        conn.execute(
            "INSERT OR REPLACE INTO post_stats (draft_id, views, likes, replies, reposts, quotes, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (row["id"], got.get("views", 0), got.get("likes", 0), got.get("replies", 0), got.get("reposts", 0),
             got.get("quotes", 0), _iso(now_utc)))
        conn.commit()
        read += 1
    return read


def fresh_drafts_today(conn: sqlite3.Connection, now: dt.datetime | str | None = None) -> int:
    """How many drafts today's fresh shortlist produced (excluding wishes, refills and reposts)."""
    now_utc = _as_utc(now)
    berlin_midnight = now_utc.astimezone(schedule.TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    since = _iso(berlin_midnight)
    count = 0
    for row in conn.execute("SELECT payload FROM drafts WHERE created_at >= ?", (since,)).fetchall():
        try:
            payload = json.loads(row["payload"])
        except (ValueError, TypeError):
            payload = {}
        if not payload.get("wish") and not payload.get("refill") and not payload.get("repost_of"):
            count += 1
    return count


def _recent_lines(conn: sqlite3.Connection, now_utc: dt.datetime, days: int) -> set[str]:
    if days <= 0:
        return set()
    cutoff = _iso(now_utc - dt.timedelta(days=days))
    lines: set[str] = set()
    for row in conn.execute(
        "SELECT payload FROM drafts WHERE created_at >= ? AND status NOT IN ('rejected', 'expired')",
        (cutoff,),
    ).fetchall():
        try:
            product = json.loads(row["payload"]).get("product") or {}
        except (ValueError, AttributeError):
            continue
        lines.add(shortlist.line_key(product))
        if product.get("pair"):
            lines.add(shortlist.line_key(product["pair"]))
    for row in conn.execute(
        "SELECT product FROM reposts WHERE created_at >= ? AND status NOT IN ('skipped', 'failed')",
        (cutoff,),
    ).fetchall():
        try:
            product = json.loads(row["product"]) or {}
        except (ValueError, AttributeError):
            continue
        lines.add(shortlist.line_key(product))
    return lines


def candidates(conn: sqlite3.Connection, cfg: dict, now: dt.datetime | str | None = None,
               check: Callable[[dict], tuple[bool, str]] | None = None,
               limit: int | None = None) -> list[dict]:
    """Old published products eligible for reposting today, ranked by the shortlist score."""
    setup(conn)
    rcfg = _cfg(cfg)
    sc = cfg["shortlist"]
    groups = cfg.get("groups") or shortlist.DEFAULT_GROUPS
    now_utc = _as_utc(now)
    min_cutoff = now_utc - dt.timedelta(days=int(rcfg["min_days"]))
    cooldown_cutoff = _iso(now_utc - dt.timedelta(days=int(rcfg["cooldown_days"])))

    # 1. Last published draft per (store, product_id).
    last_pub: dict[tuple[str, str], tuple[dt.datetime, int]] = {}
    for row in conn.execute(
        "SELECT id, store, product_id, created_at, decided_at, payload FROM drafts WHERE status = 'published' ORDER BY id"
    ).fetchall():
        try:
            payload = json.loads(row["payload"])
        except (ValueError, TypeError):
            payload = {}
        pub_at = _published_at(row, payload)
        key = (row["store"], str(row["product_id"]))
        prev = last_pub.get(key)
        if prev is None or pub_at >= prev[0]:
            last_pub[key] = (pub_at, row["id"])

    if not last_pub:
        return []

    # 2. Exclusions: rejected by owner, currently in-progress, or reposted/suggested within cooldown_days.
    rejected = {
        (r["store"], str(r["product_id"]))
        for r in conn.execute("SELECT DISTINCT store, product_id FROM drafts WHERE status = 'rejected'").fetchall()
    }
    active = {
        (r["store"], str(r["product_id"]))
        for r in conn.execute(
            "SELECT DISTINCT store, product_id FROM drafts "
            "WHERE status IN ('drafted', 'posting', 'pending', 'approved', 'image_pending', 'ready')"
        ).fetchall()
    }
    cooled = {
        (r["store"], str(r["product_id"]))
        for r in conn.execute(
            "SELECT DISTINCT store, product_id FROM reposts "
            "WHERE created_at >= ? OR coalesce(decided_at, '') >= ?",
            (cooldown_cutoff, cooldown_cutoff),
        ).fetchall()
    }
    for r in conn.execute(
        "SELECT store, product_id, payload FROM drafts WHERE created_at >= ?",
        (cooldown_cutoff,),
    ).fetchall():
        try:
            payload = json.loads(r["payload"])
        except (ValueError, TypeError):
            continue
        if payload.get("repost_of"):
            cooled.add((r["store"], str(r["product_id"])))

    # 3. Current catalog rows, eligibility and shortlist scoring.
    products = {
        (r["store"], str(r["product_id"])): dict(r)
        for r in conn.execute("SELECT * FROM products WHERE price_eur IS NOT NULL").fetchall()
    }
    valid_coupons = coupons.active(conn)
    coupon_weight = sc.get("coupon_weight", 2.0)

    scored: list[dict] = []
    for key, (pub_at, source_id) in last_pub.items():
        if pub_at > min_cutoff:
            continue
        if key in rejected or key in active or key in cooled:
            continue
        item = products.get(key)
        if not item:
            continue
        group, _ = shortlist.eligible(item, cfg)
        if group not in groups:
            continue
        s = shortlist.score(item["rating"], item["review_count"], item["brand"], sc.get("preferred_brands", []))
        if not catalog.is_gift_set(item) and item["price_eur"] > sc.get("sweet_spot_eur", 10):
            s *= 0.75
        if catalog.HAND_CREAM.search(item.get("name") or ""):
            s *= sc.get("hand_cream_weight", 1.0)
        best = coupons.best_for(item, valid_coupons)
        if best:
            item["coupon"] = coupons.summary(best)
            if best["applies_to"] != "all":
                s *= 1.0 + coupon_weight * coupons.effective_pct(best) / 100
        item["score"] = round(s, 4)
        item["group"] = group
        item["repost_of"] = source_id
        item["last_published_at"] = _iso(pub_at)
        scored.append(item)

    stats = _stats_map(conn)
    for item in scored:
        item["stats"] = stats.get(item["repost_of"])
    top = max((engagement(i["stats"]) for i in scored), default=0.0)
    if top > 0:  # a post people reacted to ranks higher: up to (1 + hot_weight)x for the hottest
        for item in scored:
            eng = engagement(item["stats"])
            item["score"] = round(item["score"] * (1 + float(rcfg["hot_weight"]) * eng / top), 4)
            item["hot"] = eng >= 0.5 * top
    scored.sort(key=lambda x: x["score"], reverse=True)

    # 4. Line repeat rule + safety & dm in-store stock check.
    line_days = int(sc.get("line_repeat_days", 0) or 0)
    used_lines = _recent_lines(conn, now_utc, line_days)
    safety = shortlist.with_store_stock(check or catalog.make_safety_checker(conn), cfg)

    out: list[dict] = []
    if limit is not None and limit <= 0:
        return out
    for item in scored:
        lk = shortlist.line_key(item)
        if line_days and lk in used_lines:
            continue
        try:
            ok, reason = safety(item)
        except Exception as err:
            ok, reason = False, f"safety check failed: {err}"
        if not ok:
            print(f"skip repost {item.get('brand')} {(item.get('name') or '')[:40]}: {reason}", file=sys.stderr)
            continue
        out.append(item)
        if line_days:
            used_lines.add(lk)
        if limit is not None and len(out) >= limit:
            break
    return out


# ---- storage & taps --------------------------------------------------------------------------------------

def get(conn: sqlite3.Connection, repost_id: int) -> sqlite3.Row | None:
    setup(conn)
    return conn.execute("SELECT * FROM reposts WHERE id = ?", (repost_id,)).fetchone()


def decide(conn: sqlite3.Connection, repost_id: int, status: str, now: dt.datetime | str | None = None) -> bool:
    """Atomically record the owner's tap on a suggestion ('chosen' or 'skipped'). Returns False if already decided."""
    setup(conn)
    if status not in ("chosen", "skipped"):
        return False
    ts = _iso(_as_utc(now))
    cur = conn.execute(
        "UPDATE reposts SET status = ?, decided_at = ? WHERE id = ? AND status = 'offered'",
        (status, ts, repost_id),
    )
    conn.commit()
    return cur.rowcount == 1


def _claim_chosen(conn: sqlite3.Connection, repost_id: int) -> bool:
    cur = conn.execute(
        "UPDATE reposts SET status = 'drafting', claimed_at = ? WHERE id = ? AND status = 'chosen'",
        (db.now(), repost_id),
    )
    conn.commit()
    return cur.rowcount == 1


def recover_stale(conn: sqlite3.Connection, now: dt.datetime | str | None = None) -> list[int]:
    setup(conn)
    cutoff = _iso(_as_utc(now) - dt.timedelta(minutes=STALE_MINUTES))
    stuck = [r["id"] for r in conn.execute(
        "SELECT id FROM reposts WHERE status = 'drafting' AND coalesce(claimed_at, '') < ?", (cutoff,)
    ).fetchall()]
    for rid in stuck:
        conn.execute("UPDATE reposts SET status = 'failed', note = 'drafting stopped half-way' WHERE id = ?", (rid,))
    if stuck:
        conn.commit()
    return stuck


# ---- Discord cards ---------------------------------------------------------------------------------------

def suggestion_components(repost_id: int, status: str = "offered") -> list[dict]:
    from babebasket import buttons

    if status in ("chosen", "drafting", "done"):
        return buttons._rows([buttons._button("Đã chọn đăng lại", buttons._id(buttons.REPOST, repost_id, "done"),
                                              buttons.GREEN, "🔁", True)])
    if status == "skipped":
        return buttons._rows([buttons._button("Đã bỏ qua", buttons._id(buttons.REPOST, repost_id, "done"),
                                              buttons.GREY, None, True)])
    if status != "offered":
        return buttons._rows([buttons._button("Đã xử lý", buttons._id(buttons.REPOST, repost_id, "done"),
                                              buttons.GREY, None, True)])
    return buttons._rows([
        buttons._button("Đăng lại", buttons._id(buttons.REPOST, repost_id, "repost"), buttons.GREEN, "🔁"),
        buttons._button("Bỏ qua", buttons._id(buttons.REPOST, repost_id, "skip"), buttons.GREY),
    ])


def suggestion_card(repost_id: int, product: dict, source_draft_id: int, last_published_at: str,
                    status: str = "offered") -> dict:
    rating = (f"{product['rating']:.1f}★ ({product['review_count']})"
              if product.get("review_count") and product.get("rating") is not None
              else "chưa có đánh giá")
    price = f"€{product['price_eur']:.2f}" if product.get("price_eur") is not None else "?"
    last_date = format_ddmm(last_published_at)
    name = f"{product.get('brand') or ''} {product.get('name') or ''}".strip()
    link = (f" · [{product['store']}](<{product['product_url']}>)"
            if product.get("product_url") else f" · {product.get('store') or ''}")
    content = (
        f"🔁 **Gợi ý đăng lại** (bài #{source_draft_id}, đăng lần cuối {last_date})\n"
        f"**{name}** · {price} · {rating}{link}"
    )
    return {
        "content": content[:1990],
        "components": suggestion_components(repost_id, status),
        "allowed_mentions": {"parse": []},
        "flags": 4,  # no link previews
    }


def dashboard_lines(conn: sqlite3.Connection) -> str:
    """The open suggestions for the overview post, numbered like their buttons."""
    rows = _open_rows(conn)
    if not rows:
        return ""
    lines = ["🔁 **Gợi ý đăng lại** (bài đã đăng lâu, bài hot xếp trước)"]
    for n, row in enumerate(rows, 1):
        product = json.loads(row["product"])
        name = f"{product.get('brand') or ''} {product.get('name') or ''}".strip()[:46]
        rating = (f"{product['rating']:.1f}★ ({product['review_count']})"
                  if product.get("review_count") and product.get("rating") is not None else "chưa có đánh giá")
        price = f"€{product['price_eur']:.2f}" if product.get("price_eur") is not None else "?"
        hot = stats_line(product.get("stats"))
        lines.append(f"{n}. **{name}** · {price} · {rating}" + (f" · {hot}" if hot else "")
                     + f" · đăng {format_ddmm(row['last_published_at'])}")
    return "\n".join(lines)


def _open_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    setup(conn)
    post = coupons._kv(conn, "dashboard_post")
    if not post:
        return []
    rows = conn.execute("SELECT * FROM reposts WHERE status = 'offered' AND message_id = ? ORDER BY id DESC LIMIT 4",
                        (str(post),)).fetchall()
    return list(reversed(rows))


def dashboard_rows(conn: sqlite3.Connection) -> list[dict]:
    """One row of buttons per open suggestion: 🔁 Đăng lại n · Bỏ qua n."""
    from babebasket import buttons

    return buttons._rows(*[
        [buttons._button(f"Đăng lại {n}", buttons._id(buttons.REPOST, row["id"], "repost"), buttons.GREEN, "🔁"),
         buttons._button(f"Bỏ qua {n}", buttons._id(buttons.REPOST, row["id"], "skip"), buttons.GREY)]
        for n, row in enumerate(_open_rows(conn), 1)])


def _unarchive(thread: str) -> None:
    from babebasket import discord

    discord._call("PATCH", f"/channels/{thread}", {"archived": False})


def _target_channel(conn: sqlite3.Connection, cfg: dict, create_post=None, unarchive=None) -> str:
    """Forum post for repost suggestions (created once and saved in kv), or fallback to approval channel."""
    disc = cfg.get("discord") or {}
    forum = str(disc.get("forum_channel_id") or "")
    channel = str(disc.get("channel_id") or "")
    if not forum:
        return channel
    thread = coupons._kv(conn, KV_THREAD)
    if thread:
        if unarchive:
            try:
                unarchive(thread)
            except Exception as err:
                print(f"! repost post unarchive: {err}", file=sys.stderr)
        return thread
    if create_post is None:
        return forum
    intro = {
        "content": ("🔁 **Gợi ý đăng lại bài cũ**\n"
                    "Mỗi ngày bot gợi ý vài sản phẩm đã đăng lâu nhưng vẫn bán tốt. "
                    "Bấm **🔁 Đăng lại** để tạo bài mới hoặc **Bỏ qua** để ẩn 90 ngày."),
        "allowed_mentions": {"parse": []},
    }
    thread = create_post(forum, "🔁 Gợi ý đăng lại", intro)
    coupons._kv(conn, KV_THREAD, str(thread))
    return str(thread)


def _claim_offer_day(conn: sqlite3.Connection, berlin_day: str) -> bool:
    """Atomically claim today's offer slot so overlapping `check` runs cannot double-post."""
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (KV_OFFERED_DAY,)).fetchone()
        if row and row[0] == berlin_day:
            conn.rollback()
            return False
        conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (KV_OFFERED_DAY, berlin_day))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def _release_offer_day(conn: sqlite3.Connection, berlin_day: str) -> None:
    conn.execute("DELETE FROM kv WHERE key = ? AND value = ?", (KV_OFFERED_DAY, berlin_day))
    conn.commit()


def offer(conn: sqlite3.Connection, cfg: dict, now: dt.datetime | str | None = None,
          send=None, unarchive=None, create_post=None, check=None, to_overview: bool = False) -> int:
    """Once per Berlin day, post up to [repost] per_day suggestion cards. Returns how many were posted."""
    from babebasket import discord

    setup(conn)
    rcfg = _cfg(cfg)
    if not rcfg.get("enabled", True):
        return 0
    now_utc = _as_utc(now)
    berlin_day = now_utc.astimezone(schedule.TZ).date().isoformat()
    if not _claim_offer_day(conn, berlin_day):
        return 0

    sent_count = 0
    try:
        per_day = int(rcfg.get("per_day", 3))
        fresh = fresh_drafts_today(conn, now_utc)
        share = float(rcfg.get("share") or 0)
        if 0 < share < 1:  # reposts are about `share` of everything offered: fresh * share / (1 - share)
            cap = int(rcfg["max_per_day"])
            per_day = min(cap, max(1, math.ceil(fresh * share / (1 - share))))
            if fresh < 3:  # the pool of new products is running dry: lean on old posts
                per_day = min(cap, per_day + (3 - fresh))
        elif fresh < 3:
            per_day = min(5, per_day + (3 - fresh))
        if per_day <= 0:
            return 0

        berlin_midnight = now_utc.astimezone(schedule.TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        already_offered = conn.execute(
            "SELECT COUNT(*) FROM reposts WHERE created_at >= ?", (_iso(berlin_midnight),)
        ).fetchone()[0]
        remaining = per_day - already_offered
        if remaining <= 0:
            return 0

        picks = candidates(conn, cfg, now=now_utc, check=check, limit=remaining)
        if not picks:
            return 0

        overview = coupons._kv(conn, "dashboard_post") if to_overview else None
        if to_overview and not overview:
            _release_offer_day(conn, berlin_day)
            return 0
        target = None
        if not to_overview:
            if send is None:
                create_post = create_post or discord.create_post
                unarchive = unarchive or _unarchive
                send = discord._send
            target = _target_channel(conn, cfg, create_post=create_post, unarchive=unarchive)
            if not target:
                _release_offer_day(conn, berlin_day)
                return 0

        ts = _iso(now_utc)
        for item in picks:
            source_id = int(item["repost_of"])
            last_pub = item["last_published_at"]
            product_json = json.dumps(item, ensure_ascii=False)
            # Insert first so an immediate button tap finds the row as 'offered'.
            cur = conn.execute(
                "INSERT INTO reposts (created_at, store, product_id, source_draft_id, last_published_at, product, status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'offered')",
                (ts, item["store"], str(item["product_id"]), source_id, last_pub, product_json),
            )
            conn.commit()
            repost_id = cur.lastrowid
            if to_overview:  # the suggestion lives in the pinned overview post, which the next check redraws
                conn.execute("UPDATE reposts SET message_id = ? WHERE id = ?", (str(overview), repost_id))
                conn.commit()
                sent_count += 1
                print(f"repost #{repost_id}: offered #{source_id} {item.get('brand')} · {(item.get('name') or '')[:45]}")
                continue
            card = suggestion_card(repost_id, item, source_id, last_pub)
            try:
                msg = send(target, card)
            except Exception as err:
                conn.execute("DELETE FROM reposts WHERE id = ?", (repost_id,))
                conn.commit()
                print(f"! repost suggestion #{repost_id}: {err}", file=sys.stderr)
                continue
            conn.execute("UPDATE reposts SET message_id = ? WHERE id = ?", (str(msg["id"]), repost_id))
            conn.commit()
            sent_count += 1
            print(f"repost #{repost_id}: offered #{source_id} {item.get('brand')} · {(item.get('name') or '')[:45]}")

        if sent_count == 0:
            _release_offer_day(conn, berlin_day)
        return sent_count
    except Exception:
        if sent_count == 0:
            _release_offer_day(conn, berlin_day)
        raise


def make_chosen(conn: sqlite3.Connection, cfg: dict, make_draft) -> list[int]:
    """Draft every chosen repost suggestion. Returns the new draft ids."""
    from babebasket import usage

    setup(conn)
    recover_stale(conn)
    new_ids: list[int] = []
    rows = conn.execute("SELECT * FROM reposts WHERE status = 'chosen' ORDER BY id").fetchall()
    for row in rows:
        repost_id = row["id"]
        if not _claim_chosen(conn, repost_id):
            continue
        try:
            product = json.loads(row["product"])
            payload = make_draft(product, cfg)
        except Exception as err:
            usage.flush(conn, None)
            print(f"! repost #{repost_id}: {err}", file=sys.stderr)
            conn.execute("UPDATE reposts SET status = 'failed', note = ? WHERE id = ?",
                         (str(err)[:300], repost_id))
            conn.commit()
            continue
        payload["repost_of"] = row["source_draft_id"]
        payload["repost_last_published_at"] = row["last_published_at"]
        draft_id = db.add_draft(conn, product["store"], str(product["product_id"]), payload)
        usage.flush(conn, draft_id)
        conn.execute("UPDATE reposts SET status = 'done', draft_id = ? WHERE id = ?", (draft_id, repost_id))
        conn.commit()
        new_ids.append(draft_id)
        print(f"draft #{draft_id}: repost of #{row['source_draft_id']} "
              f"{product.get('brand')} · {(product.get('name') or '')[:50]}")
    return new_ids
