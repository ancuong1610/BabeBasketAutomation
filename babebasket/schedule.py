"""Randomised publish times: approved posts wait in a queue and go out spread over the day.

Posting every approved draft the moment it is approved looks like a bot. With `[schedule] enabled`, the
approved image gets a slot instead: at least `min_gap_minutes` after the previous slot, with a random extra
up to `max_gap_minutes`, and only inside the daily window (Berlin time). `publish` posts a draft once its
slot has come.
"""

from __future__ import annotations

import datetime as dt
import random
from zoneinfo import ZoneInfo

from babebasket import coupons

TZ = ZoneInfo("Europe/Berlin")
LAST_SLOT = "publish_last_slot"   # latest slot handed out
LAST_DONE = "publish_last_done"   # when the latest scheduled post actually went out


def enabled(cfg: dict) -> bool:
    return bool(cfg.get("schedule", {}).get("enabled"))


def _settings(cfg: dict) -> tuple[dt.time, dt.time, float, float]:
    s = cfg.get("schedule", {})
    start = dt.time.fromisoformat(s.get("window_start", "09:00"))
    end = dt.time.fromisoformat(s.get("window_end", "21:00"))
    low = float(s.get("min_gap_minutes", 10))
    return start, end, low, max(low, float(s.get("max_gap_minutes", 45)))


def _parse(value: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(value) if value else None


def next_slot(cfg: dict, conn, now: dt.datetime | None = None, rng: random.Random | None = None) -> dt.datetime:
    """Reserve and return the next publish time (UTC)."""
    rng = rng or random
    now = now or dt.datetime.now(dt.timezone.utc)
    start, end, low, high = _settings(cfg)
    last = _parse(coupons._kv(conn, LAST_SLOT))
    if last and last > now:
        slot = last + dt.timedelta(minutes=rng.uniform(low, high))
    else:  # nothing waiting: a short random delay, but never closer than min gap to the previous post
        slot = now + dt.timedelta(minutes=rng.uniform(1, low))
        done = _parse(coupons._kv(conn, LAST_DONE))
        if done and slot < done + dt.timedelta(minutes=low):
            slot = done + dt.timedelta(minutes=rng.uniform(low, high))
    local = slot.astimezone(TZ)
    if local.time() < start or local.time() > end:
        day = local.date() if local.time() < start else local.date() + dt.timedelta(days=1)
        local = dt.datetime.combine(day, start, TZ) + dt.timedelta(minutes=rng.uniform(0, low))
        slot = local.astimezone(dt.timezone.utc)
    coupons._kv(conn, LAST_SLOT, slot.isoformat(timespec="seconds"))
    return slot


def due(payload: dict, now: dt.datetime | None = None) -> bool:
    """A draft without a slot (older drafts, schedule off) is always due."""
    slot = _parse(payload.get("publish_at"))
    return slot is None or slot <= (now or dt.datetime.now(dt.timezone.utc))


def gap_passed(cfg: dict, conn, now: dt.datetime | None = None) -> bool:
    """True when the previous scheduled post is at least min gap old."""
    done = _parse(coupons._kv(conn, LAST_DONE))
    if not done:
        return True
    return (now or dt.datetime.now(dt.timezone.utc)) >= done + dt.timedelta(minutes=_settings(cfg)[2])


def mark_done(conn, now: dt.datetime | None = None) -> None:
    coupons._kv(conn, LAST_DONE, (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"))


def local_label(slot: dt.datetime) -> str:
    return slot.astimezone(TZ).strftime("%H:%M ngày %d/%m (giờ Đức)")
