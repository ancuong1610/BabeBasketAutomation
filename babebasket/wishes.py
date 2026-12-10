"""The owner asks for a product herself (owner 2026-12-10): "kem tay mùi vani", "Gliss", or a dm/Rossmann link.

Flow, all in the review forum's pinned "🔎 Yêu cầu sản phẩm" post (`[discord] wish_thread_id`, made by
`python -m babebasket wish-panel`):

1. The owner taps "Tôi muốn sản phẩm…" and types what she wants (the bot stores it: `record`).
2. `check` looks for it (`find`): first in today's drafts (then it just points at that post), else in the whole
   scraped catalogue with the usual rules (rating, price, no lips or gas sprays, in stock in her dm stores),
   best score first. It answers with up to 3 options and a button for each (`offer`).
3. She taps one (`choose`); the next `check` drafts it like any other product (`make_chosen`) and the card shows
   up in the forum. The "one line per 30 days" and "one type per day" rules do not apply: she chose it.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import sys
import unicodedata

from babebasket import catalog, db, shortlist

MAX_OPTIONS = 3
CHECK_AT_MOST = 12   # store-stock lookups per wish (network calls)

SCHEMA = """
CREATE TABLE IF NOT EXISTS wishes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    text TEXT NOT NULL,
    -- new -> offered (options sent) -> chosen -> done | none (nothing fits) | failed
    status TEXT NOT NULL DEFAULT 'new',
    options TEXT, message_id TEXT, chosen INTEGER, draft_id INTEGER, note TEXT, claimed_at TEXT
);
"""

# Vietnamese (and English) words the owner may type -> what the German product names say.
WORDS = [
    (r"kem dưỡng tay|kem tay|hand ?cream|handcreme", r"hand(creme|balsam|lotion|serum|maske)|hand-? ?(&|und) ?nagel"),
    (r"kem chân|foot ?cream", r"fuß|fuss|foot"),
    (r"dầu gội|gội đầu|shampoo", r"shampoo"),
    (r"dầu xả|conditioner|spülung", r"spülung|conditioner"),
    (r"mặt nạ tóc|ủ tóc|hair ?mask|haarkur", r"haarkur|haarmaske|hair ?mask|\bkur\b"),
    (r"dầu dưỡng tóc|tinh dầu tóc|hair ?oil", r"haaröl|hair ?oil|haar-?öl"),
    (r"xịt dưỡng|leave.?in", r"leave.?in|sprühkur|spray ?conditioner"),
    (r"chống nhiệt|heat ?protect", r"hitzeschutz|heat ?protect"),
    (r"sữa tắm|shower ?gel|duschgel", r"dusch|shower|cremedusche"),
    (r"bơ dưỡng thể|body ?butter", r"body ?butter|körperbutter"),
    (r"sữa dưỡng thể|dưỡng thể|body ?lotion", r"bodylotion|körpermilch|body ?(lotion|milk|creme|butter)|körperlotion"),
    (r"tẩy da chết|tẩy tế bào chết|scrub|peeling", r"peeling|scrub"),
    (r"lăn nách|khử mùi|deo", r"deo|antitranspirant"),
    (r"kem dưỡng da mặt|kem dưỡng mặt|kem mặt|face ?cream", r"gesichtscreme|tagescreme|nachtcreme|face ?cream"),
    (r"kem dưỡng|cream\b", r"creme|cream"),
    (r"sữa rửa mặt|cleanser", r"waschgel|reinigung|cleanser|waschschaum"),
    (r"tóc xoăn|curly", r"locken|curl"),
    (r"tóc dầu", r"fettig"),
    (r"tóc khô|tóc hư", r"trocken|repair|strapaziert|kaputt"),
    (r"da khô", r"trocken"),
    (r"vani|vanilla", r"vanill"),
    (r"dâu tây|dâu|strawberry|strawberries", r"erdbeer|strawberr"),
    (r"cam|orange", r"orange|mandarin|zitrus|citrus"),
    (r"chanh|lemon", r"zitrone|lemon|limette|lime"),
    (r"dừa|coconut", r"kokos|coconut"),
    (r"sô ?cô ?la|socola|chocolate", r"schoko|chocolate|kakao|cocoa"),
    (r"ca ?cao|cocoa", r"kakao|cocoa"),
    (r"bánh quy|cookie", r"cookie|keks"),
    (r"bánh|cake", r"cake|kuchen|cookie|keks"),
    (r"kẹo|candy", r"candy|bonbon|zuckerwatte|karamell|caramel"),
    (r"hoa hồng|roses?", r"\brosen?|\brose\b|wildrose"),
    (r"oải hương|lavender", r"lavendel|lavender"),
    (r"hoa lan|orchid", r"orchidee|orchid"),
    (r"đào|peach", r"pfirsich|peach"),
    (r"lựu|pomegranate", r"granatapfel|pomegranate"),
    (r"mật ong|honey", r"honig|honey"),
    (r"bạc hà|mint", r"minze|mint|menthol"),
    (r"trà xanh|matcha|green tea", r"grüne[rnm]? tee|grüntee|green tea|matcha"),
    (r"không mùi|không hương", r"parfumfrei|ohne parfum|sensitiv"),
    (r"giáng sinh|noel|christmas", r"winter|weihnacht|christmas|xmas|zimt|lebkuchen"),
    (r"nam|men\b", r"\bmen\b|männer|for men"),
]


SEARCH_ORDER: list[str] = []   # filled below: the Vietnamese spellings of WORDS, in the same order


def _plain(text: str) -> str:
    """Lower case without accents ("dầu gội" = "dau goi" typed fast on a phone; "fußbad" = "fussbad")."""
    text = (text or "").lower().replace("đ", "d").replace("ß", "ss").replace("’", "'")
    return "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))


# What to type into dm's search for each Vietnamese word above (keyed by the word's first spelling).
SEARCH_WORD = {
    "kem dưỡng tay": "Handcreme", "kem chân": "Fußcreme", "dầu gội": "Shampoo", "dầu xả": "Spülung",
    "mặt nạ tóc": "Haarkur", "dầu dưỡng tóc": "Haaröl", "xịt dưỡng": "Leave-in", "chống nhiệt": "Hitzeschutz",
    "sữa tắm": "Duschgel", "bơ dưỡng thể": "Body Butter", "sữa dưỡng thể": "Bodylotion", "tẩy da chết": "Peeling",
    "lăn nách": "Deo", "kem dưỡng da mặt": "Gesichtscreme", "kem dưỡng": "Creme", "sữa rửa mặt": "Waschgel",
    "tóc xoăn": "Locken", "tóc dầu": "fettiges Haar", "tóc khô": "trockenes Haar", "da khô": "trockene Haut",
    "vani": "Vanille", "dâu tây": "Erdbeere", "cam": "Orange", "chanh": "Zitrone", "dừa": "Kokos",
    "sô ?cô ?la": "Schokolade", "ca ?cao": "Kakao", "bánh quy": "Cookie", "bánh": "Kuchen", "kẹo": "Candy",
    "hoa hồng": "Rose", "oải hương": "Lavendel", "hoa lan": "Orchidee", "đào": "Pfirsich", "lựu": "Granatapfel",
    "mật ong": "Honig", "bạc hà": "Minze", "trà xanh": "Grüntee", "không mùi": "parfumfrei",
    "giáng sinh": "Winter", "nam": "Men",
}


# Typed with accents, the accents count ("dầu" oil is not "dâu" strawberry, "cảm" not "cam" orange); typed
# without any, the plain forms are the best we can do.
SEARCH_ORDER = [vi for vi, _ in WORDS]
WORDS = [(re.compile(rf"(?<!\w)(?:{vi})(?!\w)", re.I), re.compile(rf"(?<!\w)(?:{_plain(vi)})(?!\w)", re.I),
          re.compile(de, re.I)) for vi, de in WORDS]
FILLER = {_plain(w) for w in """tôi muốn cần tìm cho mình em anh chị loại sản phẩm sp hãng của có mùi hương vị với và hoặc là
                cái các những một hot trend đang hay nào gì nhé nha đi thì về the a an of with and or for
                some any please""".split()}
DM_URL = re.compile(r"dm\.de\S*?/p/d/(\d+)", re.I)
DM_EAN_URL = re.compile(r"dm\.de/\S*?-p(\d{8,14})\.html", re.I)   # older links carry the barcode
ROSSMANN_URL = re.compile(r"rossmann\.de/\S*/p/(\d{8,14})", re.I)


STALE_MINUTES = 15  # a wish 'offering' or 'drafting' this long: that run died (sleep, reboot, kill)


def setup(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    if "claimed_at" not in {r[1] for r in conn.execute("PRAGMA table_info(wishes)")}:
        conn.execute("ALTER TABLE wishes ADD COLUMN claimed_at TEXT")
        conn.commit()


def _claim(conn: sqlite3.Connection, wish_id: int, old: str, new: str) -> bool:
    cur = conn.execute("UPDATE wishes SET status = ?, claimed_at = ? WHERE id = ? AND status = ?",
                       (new, db.now(), wish_id, old))
    conn.commit()
    return cur.rowcount == 1


def recover_stale(conn: sqlite3.Connection, now: dt.datetime | None = None) -> list[int]:
    """Neon audit 2026-12-10: a run that died mid-way left wishes stuck. 'offering' is searched again;
    'drafting' fails (a draft may already exist, so it is never drafted twice) and she is told."""
    now = now or dt.datetime.now(dt.timezone.utc)
    cutoff = (now - dt.timedelta(minutes=STALE_MINUTES)).isoformat(timespec="seconds")
    conn.execute("UPDATE wishes SET status = 'new' WHERE status = 'offering' AND coalesce(claimed_at, '') < ?",
                 (cutoff,))
    stuck = [r["id"] for r in conn.execute(
        "SELECT id FROM wishes WHERE status = 'drafting' AND coalesce(claimed_at, '') < ?", (cutoff,))]
    for wish_id in stuck:
        conn.execute("UPDATE wishes SET status = 'failed', note = 'drafting stopped half-way' WHERE id = ?",
                     (wish_id,))
    conn.commit()
    return stuck


def record(conn: sqlite3.Connection, text: str) -> int:
    setup(conn)
    cur = conn.execute("INSERT INTO wishes (created_at, text) VALUES (?, ?)", (db.now(), text.strip()[:500]))
    conn.commit()
    return cur.lastrowid


def get(conn: sqlite3.Connection, wish_id: int) -> sqlite3.Row | None:
    setup(conn)
    return conn.execute("SELECT * FROM wishes WHERE id = ?", (wish_id,)).fetchone()


def choose(conn: sqlite3.Connection, wish_id: int, index: int) -> bool:
    """The owner's tap on option `index` (1-based; 0 = none of them). False if the wish was already settled
    (a second tap, or two taps at once: only the first one counts)."""
    row = get(conn, wish_id)
    if not row or row["status"] != "offered":
        return False
    if not 0 <= index <= len(json.loads(row["options"] or "[]")):
        return False
    status, note = ("done", "none chosen") if index == 0 else ("chosen", None)
    cur = conn.execute("UPDATE wishes SET status = ?, chosen = ?, note = ? WHERE id = ? AND status = 'offered'",
                       (status, index, note, wish_id))
    conn.commit()
    return cur.rowcount == 1


# ---- finding it ------------------------------------------------------------------------------------------

def search_query(text: str) -> str:
    """The German words for dm's search: what each Vietnamese word means plus the brand/name words as typed."""
    accented = _plain(text) != (text or "").lower().replace("ß", "ss")
    rest = (text or "").lower() if accented else _plain(text)
    keywords = []
    for (vi, vi_plain, _), vi_src in zip(WORDS, SEARCH_ORDER):
        rx = vi if accented else vi_plain
        if rx.search(rest):
            keywords.append(SEARCH_WORD.get(vi_src.split("|")[0], ""))
            rest = rx.sub(" ", rest)
    words = [w for w in re.findall(r"[\w&'’.-]+", _plain(rest)) if len(w) > 1 and w not in FILLER and not w.isdigit()]
    return " ".join(k for k in keywords + words if k)[:120]


def terms(text: str) -> tuple[list[re.Pattern], list[str]]:
    """(patterns every product must match, plain words left over: brand or name words, matched as typed)."""
    accented = _plain(text) != (text or "").lower().replace("ß", "ss")
    rest = (text or "").lower() if accented else _plain(text)
    patterns = []
    for vi, vi_plain, de in WORDS:
        rx = vi if accented else vi_plain
        if rx.search(rest):
            patterns.append(de)
            rest = rx.sub(" ", rest)
    words = [w for w in re.findall(r"[\w&'’.-]+", _plain(rest)) if len(w) > 1 and w not in FILLER and not w.isdigit()]
    return patterns, words


def matches(product: dict, patterns: list[re.Pattern], words: list[str]) -> bool:
    text = f"{product.get('brand') or ''} {product.get('name') or ''}"
    plain = _plain(text)  # typed words: "loreal" / "l'oréal", "fussbad" / "fußbad" all count
    bare = plain.replace("'", "")
    # a typed word must start a word of the name ("min" is not inside "Vitamin"); German compounds may end it
    return all(p.search(text) for p in patterns) and all(
        re.search(rf"(?<!\w){re.escape(w)}", plain) or re.search(rf"(?<!\w){re.escape(w.replace(chr(39), ''))}", bare)
        for w in words)


def by_link(conn: sqlite3.Connection, text: str) -> tuple[dict | None, bool]:
    """(product, was a link). A dm or Rossmann product link in the wish -> that product from the catalogue."""
    m = DM_URL.search(text)
    if m:
        row = conn.execute("SELECT * FROM products WHERE store = 'dm' AND product_id = ?", (m.group(1),)).fetchone()
        return (dict(row) if row else None), True
    m = DM_EAN_URL.search(text)
    if m:
        row = conn.execute("SELECT * FROM products WHERE store = 'dm' AND ltrim(gtin, '0') = ?",
                           (m.group(1).lstrip("0"),)).fetchone()
        return (dict(row) if row else None), True
    m = ROSSMANN_URL.search(text)
    if m:
        ean = m.group(1).lstrip("0")
        row = conn.execute("SELECT * FROM products WHERE store = 'rossmann' AND ltrim(product_id, '0') = ?",
                           (ean,)).fetchone()
        return (dict(row) if row else None), True
    return None, False


def drafted_today(conn: sqlite3.Connection, since: str) -> dict[tuple[str, str], int]:
    """(store, product_id) -> draft id, for today's drafts that are still alive (incl. pairs and versions)."""
    out = {}
    for row in conn.execute("SELECT id, payload FROM drafts WHERE created_at >= ? AND status != 'rejected' "
                            "AND status != 'expired' ORDER BY id", (since,)):
        product = json.loads(row["payload"]).get("product") or {}
        for one in [product, product.get("pair") or {}, *(product.get("variants") or [])]:
            if one.get("product_id"):
                out[(one.get("store"), str(one.get("product_id")))] = row["id"]
    return out


def _dm_live(query: str) -> list[dict]:
    from babebasket.stores import dm

    return dm.search(query)


def find(conn: sqlite3.Connection, cfg: dict, text: str, since: str, check=None, live=None) -> dict:
    """What to offer for one wish: {"already": draft_id} | {"options": [...]} | {"none": reason}.

    The scraped catalogue first. If it has nothing usable (owner 2026-12-10: "scrape theo sản phẩm được yêu
    cầu"), ask dm's own search for exactly this, add what it returns to the catalogue and look again. Rossmann
    forbids search in its robots.txt, so only its already-scraped products can be offered."""
    result = _find(conn, cfg, text, since, check)
    dropped = any(p.get("ignored") for p in result.get("options", []))  # typed words no product in the catalogue has
    if ("none" not in result and not dropped) or not live or result.get("no_live"):
        return result
    first = result
    dan, ean = result.get("link_dan"), result.get("link_ean")
    query = dan or ean or search_query(text)
    if not query:
        return result
    try:
        rows = live(query)
    except Exception as err:
        print(f"! dm search «{query}»: {err}", file=sys.stderr)
        if "options" in first:
            return first
        busy = "429" in str(err)
        return {"none": result["none"].rstrip(".") + (". Tìm trực tiếp trên dm bị giới hạn tạm thời, hãy thử lại sau vài phút."
                                                      if busy else ". Tìm trực tiếp trên dm cũng lỗi.")}
    if dan:
        rows = [r for r in rows if str(r.get("product_id")) == str(dan)]
    elif ean:
        rows = [r for r in rows if str(r.get("gtin") or "").lstrip("0") == ean]
    if rows and not (dan or ean):  # the search spans all of dm (make-up, eye drops...): keep what the wish asks for
        patterns, words = terms(text)
        kept: list[str] = []
        for w in words:  # a typed word that fits none of them ("thử", a typo) is not required, as in _find
            if any(matches(r, patterns, kept + [w]) for r in rows):
                kept.append(w)
        rows = [r for r in rows if matches(r, patterns, kept)]
    if not rows:
        if "options" in first:
            return first
        return {"none": result["none"].rstrip(".") + ". Đã tìm trực tiếp trên dm.de nhưng cũng không có."}
    db.upsert_products(conn, rows)
    print(f"wish: dm search «{query}» added {len(rows)} products to the catalogue", file=sys.stderr)
    again = _find(conn, cfg, text, since, check)
    if "none" in again:
        if "options" in first:  # the live rows did not help: the catalogue's near matches still stand
            return first
        again["none"] = again["none"].rstrip(".") + ". Đã tìm trực tiếp trên dm.de."
    else:
        again["live"] = True
    return again


def _find(conn: sqlite3.Connection, cfg: dict, text: str, since: str, check=None) -> dict:
    sc = cfg["shortlist"]
    check = shortlist.with_store_stock(check or catalog.make_safety_checker(conn), cfg)
    today = drafted_today(conn, since)
    all_rows = [dict(r) for r in conn.execute("SELECT * FROM products WHERE price_eur IS NOT NULL").fetchall()]

    linked, was_link = by_link(conn, text)
    ignored: list[str] = []
    if was_link:
        if not linked:
            m = DM_URL.search(text)
            if m:  # a dm product we never scraped: dm's search can find it by its number
                return {"none": "link này chưa có trong kho hàng đã tải.", "link_dan": m.group(1)}
            m = DM_EAN_URL.search(text)
            if m:  # ... or by its barcode
                return {"none": "link này chưa có trong kho hàng đã tải.", "link_ean": m.group(1).lstrip("0")}
            return {"none": "link Rossmann này chưa có trong kho hàng đã tải (Rossmann không cho tìm tự động).",
                    "no_live": True}
        if linked.get("price_eur") is None:
            return {"none": "sản phẩm này chưa có giá trong kho", "no_live": True}
        found = [linked]
    else:
        patterns, words = terms(text)
        # Keep each typed word only if the products still match with it: "thử", "nhé" or a typo is dropped
        # (and she is told), a brand or a name word narrows the list.
        kept: list[str] = []
        brands = {_plain(p.get("brand") or "") for p in all_rows}
        words.sort(key=lambda w: not any(re.search(rf"(?<!\w){re.escape(w)}", b) for b in brands))  # brands first
        for w in words:
            if any(matches(p, patterns, kept + [w]) for p in all_rows):
                kept.append(w)
            else:
                ignored.append(w)
        words = kept
        if not patterns and not words:
            return {"none": "chưa hiểu yêu cầu, thử gõ tên hãng hoặc loại, vd: «kem tay vani», «Gliss»"}
        found = [p for p in all_rows if matches(p, patterns, words)]
        if not found:
            return {"none": "không có sản phẩm nào trong kho khớp với yêu cầu"}

    drafted = [p for p in found if (p["store"], str(p["product_id"])) in today]
    found = [p for p in found if (p["store"], str(p["product_id"])) not in today]
    if drafted and not found:  # everything that fits is already in today's posts: point at it
        return {"already": today[(drafted[0]["store"], str(drafted[0]["product_id"]))], "product": drafted[0]}

    lines = shortlist.recent_lines(conn, sc.get("line_repeat_days", 30))
    scored, why_not = [], {}
    for p in found:
        group, reason = shortlist.eligible(p, cfg)
        if group is None and was_link:
            rules_reason = reason
            group, reason = catalog.classify(p)  # her own link: rating and price rules do not apply
            if group is not None:
                p["below_rules"] = rules_reason
        if group is None:
            why_not[reason] = why_not.get(reason, 0) + 1
            continue
        rating, reviews = p.get("rating") or 0, p.get("review_count") or 0
        p["score"] = shortlist.score(rating, reviews, p.get("brand"), sc.get("preferred_brands", [])) if reviews else 0
        p["group"] = group
        scored.append(p)
    scored.sort(key=lambda p: p["score"], reverse=True)

    options, seen_variants, seen, checks = [], set(), set(), 0
    for p in scored:
        if len(options) >= MAX_OPTIONS or checks >= CHECK_AT_MOST:
            break
        if shortlist.variant_key(p) in seen_variants or (p["store"], str(p["product_id"])) in seen:
            continue
        checks += 1
        try:
            ok, reason = check(p)
        except Exception as err:
            ok, reason = False, "không còn bán trên dm" if "404" in str(err) else f"không kiểm tra được: {str(err)[:80]}"
        if not ok:
            why_not[reason] = why_not.get(reason, 0) + 1
            continue
        seen_variants.add(shortlist.variant_key(p))
        post = with_pair(p, all_rows, check)
        post = with_versions(post, scored, check, sc.get("variants_max", 1))
        ids = {(one.get("store"), str(one.get("product_id")))
               for one in [post, post.get("pair") or {}, *(post.get("variants") or [])] if one.get("product_id")}
        if ids & seen:  # a conditioner whose shampoo already came as a pair: the same post twice
            continue
        seen |= ids
        if shortlist.line_key(post) in lines:
            post["line_note"] = "dòng này đã đăng trong 30 ngày qua"
        options.append(post)
    if ignored and not was_link:
        for post in options:
            post["ignored"] = ignored
    if not options:
        top = sorted(why_not.items(), key=lambda kv: -kv[1])[:3]
        return {"none": f"có {len(found)} sản phẩm khớp nhưng không đạt chuẩn: "
                        + "; ".join(f"{in_vietnamese(r)} ({n})" for r, n in top)}
    return {"options": options}


REASONS = [  # the shop's checks speak English (logs); the owner reads Vietnamese
    (r"rating below", "dưới chuẩn đánh giá"),
    (r"no rating", "chưa có đánh giá"),
    (r"above €", "giá quá cao"),
    (r"only sold online", "chỉ bán online"),
    (r"out of stock", "hết hàng ở dm Wiesbaden"),
    (r"no store stock", "dm không có thông tin hàng ở cửa hàng"),
    (r"lip|make-?up", "đồ trang điểm/môi (không bán)"),
    (r"aerosol|gas|spray can", "bình xịt có gas (không gửi được)"),
]


def in_vietnamese(reason: str) -> str:
    for pattern, vi in REASONS:
        if re.search(pattern, reason or "", re.I):
            return vi
    return reason or "không rõ"


def with_pair(item: dict, all_rows: list[dict], check) -> dict:
    """A shampoo goes out with its matching conditioner (and the other way round), as in the daily list."""
    if catalog.hair_kind(item) not in ("shampoo", "conditioner"):
        return item
    partner = catalog.find_partner(item, all_rows)
    if partner is None:
        return item
    try:
        ok, _ = check(partner)
    except Exception:
        ok = False
    if not ok:
        return item
    shampoo, conditioner = (item, partner) if catalog.hair_kind(item) == "shampoo" else (partner, item)
    post = dict(shampoo, score=item.get("score"), group=item.get("group"))
    post["pair"] = {k: conditioner.get(k) for k in (
        "store", "product_id", "gtin", "brand", "name", "price_eur", "unit_price", "rating",
        "review_count", "categories", "image_url", "product_url")}
    return post


def with_versions(post: dict, pool: list[dict], check, max_total: int) -> dict:
    extra = []
    for other in shortlist.variants_of(post, pool, max_total):
        if len(extra) >= max_total - 1:
            break
        try:
            ok, _ = check(other)
        except Exception:
            ok = False
        if ok:
            extra.append({k: other.get(k) for k in shortlist.VARIANT_FIELDS})
    return dict(post, variants=extra) if extra else post


# ---- Discord -----------------------------------------------------------------------------------------------

def option_line(i: int, p: dict) -> str:
    rating = (f"{p['rating']:.1f}★ ({p['review_count']})" if p.get("review_count") and p.get("rating") is not None
              else "chưa có đánh giá")
    pair = f" + {p['pair']['name'][:40]}" if p.get("pair") else ""
    more = f" · {len(p['variants']) + 1} phiên bản" if p.get("variants") else ""
    notes = [n for n in (p.get("line_note"), p.get("below_rules") and f"dưới chuẩn: {p['below_rules']}") if n]
    tail = f"\n   ⚠️ {'; '.join(notes)}" if notes else ""
    if i == 1 and p.get("ignored"):
        tail += f"\n   (bỏ qua chữ không có trong tên sản phẩm nào: {', '.join(p['ignored'])})"
    return (f"**{i}.** {p.get('brand') or ''} {p.get('name') or ''}{pair} · {p.get('price_eur') or 0:.2f}€ · "
            f"{rating}{more} · [{p['store']}](<{p.get('product_url') or ''}>){tail}")


def offer_components(wish_id: int, n: int, chosen: int | None = None) -> list[dict]:
    from babebasket import buttons

    done = chosen is not None
    row = [buttons._button(str(i), buttons._id(buttons.ASK, wish_id, "pick", str(i)),
                           buttons.GREEN if chosen == i else buttons.BLUE, None, done) for i in range(1, n + 1)]
    row.append(buttons._button("Không cái nào", buttons._id(buttons.ASK, wish_id, "pick", "0"),
                               buttons.RED if chosen == 0 else buttons.GREY, None, done))
    return buttons._rows(row)


def _notice(send, thread: str, text: str) -> None:
    try:
        send(thread, {"content": text[:1990], "allowed_mentions": {"parse": []}})
    except Exception as err:
        print(f"! wish notice: {err}", file=sys.stderr)


def _unarchive(thread: str) -> None:
    from babebasket import discord

    discord._call("PATCH", f"/channels/{thread}", {"archived": False})


def offer(conn: sqlite3.Connection, cfg: dict, since: str, send=None, unarchive=None, live=None) -> int:
    """Answer every new wish in the wish post. Returns how many were answered."""
    from babebasket import discord

    setup(conn)
    thread = str(cfg.get("discord", {}).get("wish_thread_id") or "")
    if not thread:
        return 0
    unarchive = unarchive or (_unarchive if send is None else None)  # tests pass their own send
    live = _dm_live if live is None and send is None else live  # tests pass their own send
    send = send or discord._send
    for wish_id in recover_stale(conn):
        _notice(send, thread, f"⚠️ Yêu cầu #{wish_id} bị dừng giữa chừng khi đang làm bài. Hãy gửi lại yêu cầu.")
    rows = conn.execute("SELECT * FROM wishes WHERE status = 'new' ORDER BY id").fetchall()
    if rows and unarchive:
        try:  # an idle forum post gets archived by Discord; posting to it would fail
            unarchive(thread)
        except Exception as err:
            print(f"! wish post unarchive: {err}", file=sys.stderr)
    done = 0
    for row in rows:
        if not _claim(conn, row["id"], "new", "offering"):
            continue
        try:
            done += _answer(conn, row, thread, since, cfg, send, live)
        except Exception as err:
            print(f"! wish #{row['id']}: {err}", file=sys.stderr)
            conn.execute("UPDATE wishes SET status = 'failed', note = ? WHERE id = ?", (str(err)[:300], row["id"]))
            conn.commit()
            _notice(send, thread, f"⚠️ Yêu cầu «{row['text'][:80]}» bị lỗi: {str(err)[:150]}")
    return done


def _answer(conn: sqlite3.Connection, row, thread: str, since: str, cfg: dict, send, live=None) -> int:
    result = find(conn, cfg, row["text"], since, live=live)
    head = f"🔎 Yêu cầu: «{row['text'][:120]}»"
    if "already" in result:
        draft = conn.execute("SELECT payload FROM drafts WHERE id = ?", (result["already"],)).fetchone()
        thread_id = json.loads(draft["payload"]).get("thread_id") if draft else None
        where = f" → <#{thread_id}>" if thread_id else ""
        send(thread, {"content": f"{head}\n✅ Đã có trong bài hôm nay: draft #{result['already']}{where}",
                      "allowed_mentions": {"parse": []}})
        status, options = "done", None
    elif "none" in result:
        send(thread, {"content": f"{head}\n😕 Không tìm được: {result['none']}."[:1990],
                      "allowed_mentions": {"parse": []}})
        status, options = "none", None
    else:
        options = result["options"]
        lines = [option_line(i, p) for i, p in enumerate(options, 1)]
        # saved first: a tap that comes the moment the buttons show must find the wish 'offered'
        conn.execute("UPDATE wishes SET status = 'offered', options = ? WHERE id = ?",
                     (json.dumps(options, ensure_ascii=False), row["id"]))
        conn.commit()
        message = send(thread, {"content": (f"{head}\n" + "\n".join(lines))[:1950] + "\nBấm số để làm bài:",
                                "components": offer_components(row["id"], len(options)),
                                "allowed_mentions": {"parse": []}, "flags": 4})  # 4 = no link previews
        conn.execute("UPDATE wishes SET message_id = ? WHERE id = ?", (message["id"], row["id"]))
        conn.commit()
        print(f"wish #{row['id']}: offered")
        return 1
    conn.execute("UPDATE wishes SET status = ?, options = ? WHERE id = ?",
                 (status, json.dumps(options, ensure_ascii=False) if options else None, row["id"]))
    conn.commit()
    print(f"wish #{row['id']}: {status}")
    return 1


def make_chosen(conn: sqlite3.Connection, cfg: dict, make_draft, send=None) -> list[int]:
    """Draft every chosen option (the caller posts the cards). Returns the new draft ids."""
    from babebasket import discord, usage

    setup(conn)
    send = send or discord._send
    thread = str(cfg.get("discord", {}).get("wish_thread_id") or "")
    new_ids = []
    for row in conn.execute("SELECT * FROM wishes WHERE status = 'chosen' ORDER BY id").fetchall():
        if not _claim(conn, row["id"], "chosen", "drafting"):
            continue
        try:
            product = json.loads(row["options"])[row["chosen"] - 1]
            payload = make_draft(product, cfg)
        except Exception as err:
            usage.flush(conn, None)
            print(f"! wish #{row['id']}: {err}", file=sys.stderr)
            conn.execute("UPDATE wishes SET status = 'failed', note = ? WHERE id = ?", (str(err)[:300], row["id"]))
            conn.commit()
            if thread:
                _notice(send, thread, f"⚠️ Không làm được bài cho yêu cầu «{row['text'][:80]}»: {str(err)[:150]}. "
                                      "Hãy gửi lại yêu cầu.")
            continue
        payload["wish"] = {"id": row["id"], "text": row["text"]}
        draft_id = db.add_draft(conn, product["store"], product["product_id"], payload)
        usage.flush(conn, draft_id)
        conn.execute("UPDATE wishes SET status = 'done', draft_id = ? WHERE id = ?", (draft_id, row["id"]))
        conn.commit()
        new_ids.append(draft_id)
        print(f"draft #{draft_id}: wish #{row['id']} {product.get('brand')} · {(product.get('name') or '')[:50]}")
    return new_ids


def panel_card() -> dict:
    from babebasket import buttons

    return {"content": ("🔎 **Yêu cầu sản phẩm**\nMuốn đăng sản phẩm khác danh sách hôm nay? Bấm nút dưới, gõ tên "
                        "hãng, loại hoặc mùi (vd: «kem tay vani», «Gliss», «dầu gội tóc xoăn») hoặc dán link dm / "
                        "Rossmann. Khoảng 1 phút sau sẽ có tối đa 3 lựa chọn ngay trong bài này."),
            "components": buttons._rows([buttons._button("Tôi muốn sản phẩm…", buttons._id(buttons.ASK, 0, "open"),
                                                         buttons.BLUE, "🔎")]),
            "allowed_mentions": {"parse": []}}
