"""Pick the day's products: per group quota, well-rated, affordable, safe to ship, not drafted recently."""

from __future__ import annotations

import math
import re
import sqlite3
import sys
from typing import Callable

from babebasket import catalog, coupons, db

PRIOR_RATING = 4.0   # Bayesian prior: few reviews pull a rating toward this
PRIOR_WEIGHT = 50
DEFAULT_GROUPS = {"hair": {"per_day": 3}, "body": {"per_day": 2}, "extra": {"per_day": 1}}
TRUSTED_BRAND_RATING = 4.4   # a brand whose rated products average this may get a new, unrated product picked
TRUSTED_BRAND_MIN_PRODUCTS = 3
VARIANT_FIELDS = ("store", "product_id", "gtin", "brand", "name", "price_eur", "unit_price", "rating",
                  "review_count", "categories", "image_url", "product_url")


def variant_key(product: dict) -> str:
    """Brand + the first 3 words of the name: shades/scents of one product share it
    ('Lippenbalsam Lifter Glaze Oil Balm 001 …' and '… 010 …')."""
    words = re.findall(r"[^\W\d_]+", (product.get("name") or "").lower())[:3]
    return f"{(product.get('brand') or '').strip().lower()}|{' '.join(words)}"


# What a product is, for "one per line": the same brand's shower gels in five scents, deos in five
# variants or lotions in ten editions are one line (owner 2026-12-09: a new scent every day confuses buyers).
# First match wins, so the specific types come before the generic ones.
PRODUCT_TYPES = [
    ("shower", r"dusch|shower"),   # first: "Duschgel & Shampoo" is a shower gel
    ("shampoo", r"shampoo"),
    ("conditioner", r"conditioner|spülung"),
    ("hair mask", r"haarkur|haarmaske|hair ?food|\bkur\b"),
    ("leave-in", r"leave-in|sprühkur|haarmilch"),
    ("hair oil", r"haaröl|haarserum|haarspitzenfluid|hair oil"),
    ("mousse", r"schaumfestiger|haar ?mousse|(?:locken|styling|volumen) ?mousse"),
    ("heat protect", r"hitzeschutz"),
    ("hair spray", r"haarspray|haarlack"),
    ("styling", r"styling|haargel|haarwachs|stylinggel|haarpuder|haarparfum|\blocken"),
    ("hand cream", catalog.HAND_CREAM.pattern),
    ("foot", r"fuß"),
    ("deo", r"deo|antitranspirant"),
    ("scrub", r"peeling|scrub"),
    ("bath", r"badesalz|badezusatz|schaumbad|ölbad|\bbad\b"),
    ("body oil", r"körperöl|body ?oil|pflegeöl"),
    ("body lotion", r"bodylotion|körpermilch|körperlotion|body ?milk|body ?lotion|body ?butter|körperbutter"),
    ("face", r"gesicht|tagescreme|nachtcreme|serum|augen"),
    ("cream", r"creme|cream|balm|balsam"),
]
PRODUCT_TYPES = [(kind, re.compile(pattern, re.I)) for kind, pattern in PRODUCT_TYPES]


def product_type(product: dict) -> str:
    name = product.get("name") or ""
    for kind, rx in PRODUCT_TYPES:
        if rx.search(name):
            return kind
    category = (product.get("categories") or "").split(";")[0].strip().lower()
    return category or (re.findall(r"[^\W\d_]+", name.lower()) or [""])[0]


def line_key(product: dict) -> str:
    """Brand + product type: L'Oréal Men Expert's 'Duschgel Hydra Power' and 'Duschgel Barber Club' share it."""
    brand = " ".join((product.get("brand") or "").replace("’", "'").lower().split())
    return f"{brand}|{product_type(product)}"


def recent_lines(conn: sqlite3.Connection, days: int) -> set[str]:
    """Lines drafted in the last `days` days (a dropped ❌ draft does not count: another variant may go)."""
    import datetime as dt
    import json

    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat(timespec="seconds")
    lines: set[str] = set()
    for row in conn.execute("SELECT payload FROM drafts WHERE created_at >= ? AND status NOT IN ('rejected', 'expired')",
                            (cutoff,)).fetchall():
        try:
            product = json.loads(row[0]).get("product") or {}
        except (ValueError, AttributeError):
            continue
        lines.add(line_key(product))
        if product.get("pair"):
            lines.add(line_key(product["pair"]))
    return lines


def is_unrated(product: dict) -> bool:
    return not product.get("review_count") or product.get("rating") is None


def brand_ratings(rows: list[dict]) -> dict[str, float]:
    """Average rating per brand over its products with at least 10 reviews (brands with 3+ such products)."""
    by_brand: dict[str, list[float]] = {}
    for r in rows:
        if not is_unrated(r) and r["review_count"] >= 10:
            by_brand.setdefault((r.get("brand") or "").strip().lower(), []).append(r["rating"])
    return {b: sum(v) / len(v) for b, v in by_brand.items() if len(v) >= TRUSTED_BRAND_MIN_PRODUCTS}


def score(rating: float, reviews: int, brand: str, preferred: list[str]) -> float:
    adjusted = (PRIOR_RATING * PRIOR_WEIGHT + rating * reviews) / (PRIOR_WEIGHT + reviews)
    s = (adjusted - 3.5) * math.log10(reviews + 10)
    if any(p.lower() in (brand or "").lower() for p in preferred):
        s *= 1.15
    return round(s, 4)


def eligible(product: dict, cfg: dict) -> tuple[str | None, str]:
    """(group, reason). The group if the product passes category, rating and price rules."""
    group, reason = catalog.classify(product)
    if group is None:
        return None, reason
    sc = cfg["shortlist"]
    rules = {**sc, **cfg.get("groups", {}).get(group, {})}
    if is_unrated(product):
        return None, "no rating yet (only as the daily new-product pick)"
    if product["rating"] < rules["min_rating"] or product["review_count"] < rules["min_reviews"]:
        return None, f"rating below {rules['min_rating']}★/{rules['min_reviews']} reviews for {group}"
    price = product.get("price_eur")
    if price is None:
        return None, "no price"
    cap = sc.get("max_price_gift_set_eur", 40) if catalog.is_gift_set(product) else sc.get("max_price_eur", 20)
    if price > cap:
        return None, f"€{price:.2f} is above €{cap}"
    return group, ""


def with_store_stock(check: Callable[[dict], tuple[bool, str]], cfg: dict) -> Callable[[dict], tuple[bool, str]]:
    """The safety check, then: can the owner buy it in her dm stores ([dm] stores)? Rossmann is not checked.

    If dm cannot be asked (down, blocking) the product stays in: one outage must not empty the day."""
    stores = (cfg.get("dm") or {}).get("stores") or []
    if not stores:
        return check
    from babebasket.stores import dm

    seen: dict[str, tuple[bool, str]] = {}

    def checked(product: dict) -> tuple[bool, str]:
        ok, reason = check(product)
        if not ok or product.get("store") != "dm":
            return ok, reason
        dan = str(product.get("product_id"))
        if dan not in seen:
            stocked, why = dm.in_store(dan, stores)
            if stocked is None:
                print(f"! {why} for dm {dan}: kept", file=sys.stderr)
                stocked, why = True, ""
            seen[dan] = (stocked, why)
        return seen[dan]
    return checked


def _size(product: dict) -> str:
    from babebasket.llm import pack_size

    return pack_size(product.get("name") or "")


def variants_of(post: dict, pool: list[dict], max_total: int) -> list[dict]:
    """Other versions of the same line to show in the same post (owner 2026-12-09): the same brand and type,
    the same pack size and about the same price, e.g. Men Expert shower gels in other scents or a shampoo for
    curly next to one for straight hair. Best rated first; the caller still checks each one."""
    if max_total <= 1 or post.get("pair"):
        return []
    key, size, price = line_key(post), _size(post), post.get("price_eur") or 0
    out = []
    for item in pool:
        if (item["store"], item["product_id"]) == (post["store"], post["product_id"]) or item["store"] != post["store"]:
            continue
        if line_key(item) != key or _size(item) != size or catalog.hair_kind(item) in ("shampoo", "conditioner"):
            continue
        if price and abs((item.get("price_eur") or 0) - price) > 0.25 * price:
            continue
        out.append(item)
    return out


def pick(conn: sqlite3.Connection, cfg: dict, limit: int | None = None,
         check: Callable[[dict], tuple[bool, str]] | None = None,
         only_group: str | None = None, today: list[dict] | None = None) -> list[dict]:
    """Today's products. With `only_group`, a refill: up to `limit` replacements, that group first.

    `today`: products already drafted today (alone or as a pair), so a refill keeps the
    2-per-brand and one-shade-per-product rules for the whole day.
    """
    sc = cfg["shortlist"]
    groups = cfg.get("groups") or DEFAULT_GROUPS
    check = with_store_stock(check or catalog.make_safety_checker(conn), cfg)
    skip = db.recently_drafted(conn, sc["repeat_after_days"])

    ranked: dict[str, list[dict]] = {g: [] for g in groups}
    all_rows = [dict(r) for r in conn.execute("SELECT * FROM products WHERE price_eur IS NOT NULL").fetchall()]
    trusted = brand_ratings(all_rows)
    valid_coupons = coupons.active(conn)
    coupon_weight = sc.get("coupon_weight", 2.0)

    def with_coupon(item: dict) -> float:
        """Attach the best valid coupon; product/brand coupons boost the score (20 % -> x1.4 at weight 2)."""
        best = coupons.best_for(item, valid_coupons)
        if not best:
            return 1.0
        item["coupon"] = coupons.summary(best)
        return 1.0 if best["applies_to"] == "all" else 1.0 + coupon_weight * coupons.effective_pct(best) / 100
    fresh: list[dict] = []   # new products with no rating yet, from brands that rate well: the daily "gacha" pick
    for item in all_rows:
        if (item["store"], item["product_id"]) in skip:
            continue
        if is_unrated(item):
            group, _ = catalog.classify(item)
            brand_avg = trusted.get((item.get("brand") or "").strip().lower(), 0)
            cap = sc.get("max_price_gift_set_eur", 40) if catalog.is_gift_set(item) else sc.get("max_price_eur", 20)
            if group in ranked and brand_avg >= TRUSTED_BRAND_RATING and item["price_eur"] <= cap:
                item.update(score=round(brand_avg * with_coupon(item), 4), group=group, is_new=True,
                            brand_rating=round(brand_avg, 2))
                fresh.append(item)
            continue
        group, _ = eligible(item, cfg)
        if group not in ranked:
            continue
        s = score(item["rating"], item["review_count"], item["brand"], sc.get("preferred_brands", []))
        if not catalog.is_gift_set(item) and item["price_eur"] > sc.get("sweet_spot_eur", 10):
            s *= 0.75  # most customers are students: dearer products rank lower
        if catalog.HAND_CREAM.search(item.get("name") or ""):
            s *= sc.get("hand_cream_weight", 1.0)  # hand creams sell for a good price
        s *= with_coupon(item)
        item["score"], item["group"] = round(s, 4), group
        ranked[group].append(item)
    for items in ranked.values():
        items.sort(key=lambda x: x["score"], reverse=True)

    total = limit or sc["per_day"]
    out: list[dict] = []
    per_brand: dict[str, int] = {}
    used: set[tuple[str, str]] = set()   # products already in today's list, alone or as half of a pair
    variants: set[str] = set()           # one shade/scent per product per day
    lines = recent_lines(conn, sc.get("line_repeat_days", 0)) if sc.get("line_repeat_days") else set()
    per_type: dict[str, int] = {}        # owner 2026-12-09: not four mousses on one day
    type_cap = sc.get("type_per_day") or 10**6
    for p in today or []:
        brand = (p.get("brand") or "").split()[0].lower() if p.get("brand") else ""
        per_brand[brand] = per_brand.get(brand, 0) + 1
        variants.add(variant_key(p))
        used.add((p.get("store"), p.get("product_id")))
        used.update((v.get("store"), v.get("product_id")) for v in p.get("variants") or [])
        for one in ([] if p.get("_rejected") else [p, *([p["pair"]] if p.get("pair") else [])]):
            lines.add(line_key(one))
            per_type[product_type(one)] = per_type.get(product_type(one), 0) + 1
        if p.get("pair"):
            used.add((p["pair"].get("store"), p["pair"].get("product_id")))

    def with_partner(item: dict) -> tuple[dict | None, str]:
        """Shampoo and conditioner go out as a matching pair. Only a product that has NO twin of its
        line is sold on its own; if the twin exists but cannot go out today, neither does this one."""
        if catalog.hair_kind(item) not in ("shampoo", "conditioner"):
            return item, ""
        partner = catalog.find_partner(item, all_rows)
        if partner is None:
            return item, ""
        key = (partner["store"], partner["product_id"])
        if key in skip:
            return None, f"its twin {partner['name'][:40]} was drafted recently"
        if key in used:
            return None, "its twin is already in today's list"
        try:
            ok, reason = check(partner)
        except Exception as err:
            ok, reason = False, str(err)
        if not ok:
            return None, f"its twin cannot be shipped: {reason}"
        shampoo, conditioner = (item, partner) if catalog.hair_kind(item) == "shampoo" else (partner, item)
        post = dict(shampoo, score=item["score"], group=item["group"])
        post["pair"] = {k: conditioner.get(k) for k in (
            "store", "product_id", "gtin", "brand", "name", "price_eur", "unit_price", "rating",
            "review_count", "categories", "image_url", "product_url")}
        return post, ""

    def take(items: list[dict], quota: int) -> None:
        taken = 0
        for item in items:
            if taken >= quota or len(out) >= total:
                return
            if (item["store"], item["product_id"]) in used or variant_key(item) in variants:
                continue
            if line_key(item) in lines:  # one scent/edition of a brand's line, not a new one every day
                continue
            if per_type.get(product_type(item), 0) >= type_cap:  # one shampoo, one mousse... a day
                continue
            brand = (item["brand"] or "").split()[0].lower()
            if per_brand.get(brand, 0) >= 2:  # variety: at most 2 per brand per day
                continue
            try:
                ok, reason = check(item)
            except Exception as err:  # cannot verify: leave it out today
                ok, reason = False, f"safety check failed: {err}"
            post = item
            if ok:
                post, reason = with_partner(item)
                ok = post is not None
            if ok and post.get("pair") and (line_key(post["pair"]) in lines or line_key(post) in lines
                                            or per_type.get(product_type(post["pair"]), 0) >= type_cap
                                            or per_type.get(product_type(post), 0) >= type_cap):
                ok, reason = False, "its pair's line or type is already used"

            if not ok:
                print(f"skip {item['brand']} {item['name'][:40]}: {reason}", file=sys.stderr)
                continue
            per_brand[brand] = per_brand.get(brand, 0) + 1
            extra = []
            for other in variants_of(post, pool, sc.get("variants_max", 1)):
                if len(extra) >= sc.get("variants_max", 1) - 1:
                    break
                if (other["store"], other["product_id"]) in used:
                    continue
                try:
                    fine, why = check(other)
                except Exception as err:
                    fine, why = False, str(err)
                if fine:
                    extra.append(other)
                else:
                    print(f"skip variant {other['name'][:40]}: {why}", file=sys.stderr)
            if extra:
                post = dict(post, variants=[{k: v.get(k) for k in VARIANT_FIELDS} for v in extra])
                used.update((v["store"], v["product_id"]) for v in extra)
            out.append(post)
            used.add((post["store"], post["product_id"]))
            variants.add(variant_key(post))
            lines.add(line_key(post))
            per_type[product_type(post)] = per_type.get(product_type(post), 0) + 1
            if post.get("pair"):
                lines.add(line_key(post["pair"]))
                per_type[product_type(post["pair"])] = per_type.get(product_type(post["pair"]), 0) + 1
                used.add((post["pair"]["store"], post["pair"]["product_id"]))
            taken += 1

    leftovers = sorted((i for items in ranked.values() for i in items), key=lambda x: x["score"], reverse=True)
    pool = leftovers  # eligible products, best first: where the variants of a pick come from
    if only_group is not None:                    # refill after a ❌: same group first, else the best of the rest
        take(ranked.get(only_group, []), total)
        take(leftovers, total)
        return out
    fresh.sort(key=lambda x: x["score"], reverse=True)
    take(fresh, sc.get("new_per_day", 1))         # the new-product pick (if a trusted brand has one) ...
    for group, rules in groups.items():           # ... each group's own quota (a new pick uses its group's slot) ...
        already = sum(1 for p in out if p.get("group") == group)
        take(ranked.get(group, []), max(0, rules.get("per_day", 0) - already))
    take(leftovers, total)                        # ... then fill any gap with the best of the rest
    return out
