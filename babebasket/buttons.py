"""Buttons on the review cards (Discord message components) instead of reactions.

Reactions on a forum post fold behind "+N" and are small on a phone; buttons always show, carry a label and
answer the tap at once. A tap reaches us as an *interaction* that must be answered within 3 seconds, which the
minute-by-minute REST polling of `check` cannot do, so `bot.py` keeps a gateway connection open and hands every
tap to `handle()` here.

`handle()` only records what was tapped (table `taps`, one row per card) and redraws the card's buttons; the
approval logic stays in `check`, which reads the recorded taps as if they were the owner's reactions
(`emoji_taps`). Notes typed in a pop-up (✏️ edit, 🔤 new words) are stored with an id and picked up once by
`check` (`pending_note`).
"""

from __future__ import annotations

import json

from babebasket import db

PREFIX = "bb"
CAPTION, IMAGE = "cap", "img"
ASK = "ask"     # the "🔎 Yêu cầu sản phẩm" post (babebasket/wishes.py)
REPOST = "rep"  # daily repost suggestions (babebasket/repost.py)

# Same choices as the reactions (babebasket.discord): number = caption, k* = image style.
CAPTION_EMOJI = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣"]
STYLES = [("k0", "🏪", "Cửa hàng"), ("k1", "🎨", "Flat lay"), ("k3", "🤲", "Cận tay"), ("k4", "🫧", "Kết cấu")]
STYLE_EMOJI = {key: emoji for key, emoji, _ in STYLES}
APPROVE, REJECT, PHOTO, TEXT = "✅", "❌", "📷", "🔤"

GREY, BLUE, GREEN, RED = 2, 1, 3, 4  # Discord button styles: secondary, primary, success, danger
NOTE_MAX = 500


# ---- storage ---------------------------------------------------------------------------------------------

def register(conn, message_id: str, draft_id: int, kind: str, **opts) -> None:
    """A new card with buttons. `opts` (number of captions, edits left, ...) is what redrawing it needs."""
    conn.execute("INSERT OR REPLACE INTO taps (message_id, draft_id, kind, state, updated_at) VALUES (?, ?, ?, ?, ?)",
                 (str(message_id), draft_id, kind, json.dumps({"opts": opts}, ensure_ascii=False), db.now()))
    conn.commit()


def state(conn, message_id: str) -> dict | None:
    row = conn.execute("SELECT draft_id, kind, state FROM taps WHERE message_id = ?", (str(message_id),)).fetchone()
    if not row:
        return None
    return {"draft_id": row["draft_id"], "kind": row["kind"], **json.loads(row["state"])}


def _save(conn, message_id: str, st: dict) -> None:
    data = {k: v for k, v in st.items() if k not in ("draft_id", "kind")}
    conn.execute("UPDATE taps SET state = ?, updated_at = ? WHERE message_id = ?",
                 (json.dumps(data, ensure_ascii=False), db.now(), str(message_id)))
    conn.commit()


def emoji_taps(conn) -> dict[str, set[str]]:
    """Every button card's taps as the reaction emojis `check` already understands (message id -> emojis)."""
    out = {}
    for row in conn.execute("SELECT message_id, kind, state FROM taps"):
        st = json.loads(row["state"])
        taps = set()
        if row["kind"] == CAPTION:
            if st.get("caption"):
                taps.add(CAPTION_EMOJI[st["caption"] - 1])
            if st.get("style"):
                taps.add(STYLE_EMOJI[st["style"]])
            if st.get("photo"):
                taps.add(PHOTO)
        if st.get("decision") == "approve":
            taps.add(APPROVE)
        elif st.get("decision") == "reject":
            taps.add(REJECT)
        out[row["message_id"]] = taps
    return out


def note_key(message_id: str, note: dict) -> str:
    """What `check` stores once it has handled a note. Note ids restart at 1 on every card, so the card is part of it
    (a bare id made the first note on a replacement card look already handled)."""
    return f"{message_id}:{note['id']}"


def pending_note(conn, message_id: str, seen: str | int | None) -> dict | None:
    """The newest pop-up note on an image card if `check` has not handled it yet: {id, kind, text}."""
    st = state(conn, message_id)
    note = (st or {}).get("note")
    if note and note_key(message_id, note) != str(seen):
        return note
    return None


# ---- what the cards show ---------------------------------------------------------------------------------

def _id(kind: str, draft_id: int, action: str, value: str = "") -> str:
    return f"{PREFIX}|{kind}|{draft_id}|{action}|{value}"


def _button(label: str, custom_id: str, style: int = GREY, emoji: str | None = None, disabled: bool = False) -> dict:
    button = {"type": 2, "style": style, "custom_id": custom_id, "disabled": disabled}
    if label:
        button["label"] = label
    if emoji:
        button["emoji"] = {"name": emoji}
    return button


def _select(custom_id: str, placeholder: str, options: list[dict]) -> dict:
    return {"type": 3, "custom_id": custom_id, "placeholder": placeholder[:150], "options": options[:25]}


def _rows(*rows: list[dict]) -> list[dict]:
    return [{"type": 1, "components": row} for row in rows if row]


def caption_components(draft_id: int, n_captions: int, st: dict | None = None) -> list[dict]:
    """Row 1 caption number, row 2 image style, row 3 photo / approve / drop. The chosen ones turn coloured."""
    st = st or {}
    done = st.get("decision")
    chosen = st.get("caption") or 1  # no tap = caption 1, as with reactions
    captions = [_button("", _id(CAPTION, draft_id, "caption", str(i)), GREEN if i == chosen else GREY,
                        CAPTION_EMOJI[i - 1], bool(done))
                for i in range(1, min(n_captions, len(CAPTION_EMOJI)) + 1)]
    styles = [_button(label, _id(CAPTION, draft_id, "style", key), BLUE if st.get("style") == key else GREY,
                      emoji, bool(done))
              for key, emoji, label in STYLES]
    if done == "approve":
        actions = [_button(f"Đã duyệt · caption {chosen}", _id(CAPTION, draft_id, "done"), GREEN, APPROVE, True)]
    elif done == "reject":
        actions = [_button("Đã bỏ", _id(CAPTION, draft_id, "done"), RED, REJECT, True)]
    else:
        photo = "Chờ ảnh bạn gửi" if st.get("photo") else "Đổi ảnh SP"
        actions = [_button(photo, _id(CAPTION, draft_id, "photo"), BLUE if st.get("photo") else GREY, PHOTO),
                   _button("Duyệt", _id(CAPTION, draft_id, "approve"), GREEN, APPROVE),
                   _button("Bỏ", _id(CAPTION, draft_id, "reject"), RED, REJECT)]
    return _rows(captions, styles, actions)


def image_components(draft_id: int, st: dict | None = None, *, edits_left: int = 0, has_text: bool = True,
                     retry: bool = False, variants: list[dict] | None = None, daily_left: int = 0) -> list[dict]:
    st = st or {}
    done = st.get("decision")
    if done == "approve":
        return _rows([_button("Đã vào kho", _id(IMAGE, draft_id, "done"), GREEN, APPROVE, True)])
    if done == "reject":
        return _rows([_button("Đã bỏ", _id(IMAGE, draft_id, "done"), RED, REJECT, True)])
    row = [_button("Vào kho", _id(IMAGE, draft_id, "approve"), GREEN, APPROVE),
           _button("Bỏ", _id(IMAGE, draft_id, "reject"), RED, REJECT)]
    if retry and edits_left > 0:  # the AI image did not come out: the owner decides when to ask again
        row.append(_button("Thử lại ảnh AI", _id(IMAGE, draft_id, "retry"), BLUE, "🔄"))
    if edits_left > 0:
        row.append(_button(f"Sửa ảnh ({edits_left})", _id(IMAGE, draft_id, "edit"), BLUE, "✏️"))
    if has_text:
        row.append(_button("Đổi chữ", _id(IMAGE, draft_id, "text"), GREY, TEXT))
    rows = [row]
    if variants and daily_left > 0:
        if len(variants) <= 5:
            rows.append([_button(f"Trang {v['page']}", _id(IMAGE, draft_id, "vretry", str(v["page"])),
                                 BLUE if v.get("status") == "failed" else GREY, "🔄") for v in variants])
            rows.append([_button(f"Trang {v['page']}", _id(IMAGE, draft_id, "vedit", str(v["page"])),
                                 GREY, "✏️") for v in variants])
        else:
            failed = [v for v in variants if v.get("status") == "failed"]
            for i in range(0, len(failed), 5):
                rows.append([_button(f"Trang {v['page']}", _id(IMAGE, draft_id, "vretry", str(v["page"])),
                                     BLUE, "🔄") for v in failed[i:i + 5]])
            options = []
            for v in variants:
                desc = "Chưa vẽ được" if v.get("status") == "failed" else (v.get("name") or "Đã vẽ xong")
                options.append({"label": f"Trang {v['page']}", "value": str(v["page"]), "description": desc[:100]})
            rows.append([_select(_id(IMAGE, draft_id, "vretry_pick"), "🔄 Vẽ lại trang phụ...", options)])
            rows.append([_select(_id(IMAGE, draft_id, "vedit_pick"), "✏️ Sửa trang phụ (kèm ghi chú)...", options)])
    return _rows(*rows[:5])


def _redraw(st: dict) -> list[dict]:
    opts = st.get("opts") or {}
    if st["kind"] == CAPTION:
        return caption_components(st["draft_id"], opts.get("n", 4), st)
    return image_components(st["draft_id"], st, edits_left=opts.get("edits_left", 0),
                            has_text=opts.get("has_text", True), retry=opts.get("retry", False),
                            variants=opts.get("variants"), daily_left=opts.get("daily_left", 0))


WISH_FORM = ("🔎 Yêu cầu sản phẩm", "Hãng, loại, mùi hoặc link dm / Rossmann",
             "vd: kem tay vani · Gliss · dầu gội tóc xoăn")

NOTE_FORMS = {
    "edit": ("✏️ Sửa ảnh AI", "Muốn sửa gì?", "vd: sản phẩm to hơn, nền sáng hơn"),
    "vedit": ("✏️ Sửa ảnh phụ", "Muốn sửa gì?", "vd: sản phẩm to hơn, nền sáng hơn"),
    "text": ("🔤 Đổi chữ trên ảnh (miễn phí)", "Dòng 1 tiêu đề, các dòng sau là ý",
             "Tóc mềm mượt cả ngày\nKhông bết\nMùi thơm nhẹ"),
}


def _modal(message_id: str, draft_id: int, kind: str, *, page: int | None = None) -> dict:
    title, label, example = NOTE_FORMS[kind]
    if page is not None:
        title = f"✏️ Sửa Trang {page}"
    value = f"{kind}:{page}:{message_id}" if page is not None else f"{kind}:{message_id}"
    return {"type": 9, "data": {
        "custom_id": _id(IMAGE, draft_id, "note", value), "title": title,
        "components": [{"type": 1, "components": [{
            "type": 4, "custom_id": "text", "label": label, "style": 2, "required": True,
            "max_length": NOTE_MAX, "placeholder": example}]}]}}


def _only_you(text: str) -> dict:
    return {"type": 4, "data": {"content": text, "flags": 64}}  # 64 = only the person who tapped sees it


# ---- one tap ---------------------------------------------------------------------------------------------

def handle(conn, interaction: dict, owners: list[str], wish_thread_id: str | None = None) -> dict:
    """Record one tap and say how Discord should answer it (an interaction callback body).

    `interaction` holds the raw fields we use: type (3 button, 5 pop-up sent), data, user_id, message_id.
    """
    owner_set = {str(o) for o in owners}
    if owner_set and str(interaction.get("user_id")) not in owner_set:
        return _only_you("Chỉ chủ shop mới duyệt được bài này.")
    data = interaction.get("data") or {}
    parts = str(data.get("custom_id", "")).split("|")
    if len(parts) != 5 or parts[0] != PREFIX:
        return _only_you("Nút này không còn dùng được.")
    _, kind, draft_id, action, value = parts
    if kind == ASK:
        return _wish_tap(conn, int(draft_id), action, value, data, wish_thread_id=wish_thread_id)
    if kind == REPOST:
        return _repost_tap(conn, int(draft_id), action, str(interaction.get("message_id") or ""))
    if action == "note":  # pop-up sent
        note_parts = value.split(":")
        if len(note_parts) == 3:
            note_kind, page_str, message_id = note_parts
            page = int(page_str)
        else:
            note_kind, message_id = value.split(":", 1)
            page = None
        st = state(conn, message_id)
        if not st or not _current(conn, st, message_id):
            return _only_you("Thẻ ảnh này đã cũ, hãy dùng thẻ ảnh mới nhất.")
        text = _modal_text(data)
        if not text:
            return _only_you("Chưa có nội dung.")
        if busy := _queued_note(conn, st, message_id):
            return _only_you(_busy_note_message(busy))
        last = (st.get("note") or {}).get("id", 0)
        note = {"id": last + 1, "kind": note_kind, "text": text}
        if page is not None:
            note["page"] = page
        st["note"] = note
        _save(conn, message_id, st)
        if page is not None:
            return _only_you(f"Đã nhận ghi chú sửa Trang {page}. ⏳ Khoảng 1–3 phút nữa ảnh mới sẽ hiện trong bài này.")
        what = "chữ mới" if note_kind == "text" else "ghi chú sửa ảnh"
        return _only_you(f"Đã nhận {what}. ⏳ Khoảng 1 phút nữa ảnh mới sẽ hiện trong bài này.")

    message_id = str(interaction.get("message_id") or "")
    st = state(conn, message_id)
    if not st or str(st["draft_id"]) != draft_id:
        return _only_you("Không tìm thấy bài này.")
    if not _current(conn, st, message_id):
        return _only_you("Bài này đã xử lý xong hoặc thẻ đã cũ.")
    if st.get("decision"):
        return {"type": 7, "data": {"components": _redraw(st)}}  # already decided: just redraw
    if action == "caption":
        st["caption"] = int(value)
    elif action == "style":
        st["style"] = None if st.get("style") == value else value  # tap again to clear
    elif action == "photo":
        st["photo"] = not st.get("photo")
    elif action in ("approve", "reject"):
        st["decision"] = action
    elif action in ("edit", "text") and kind == IMAGE:
        if busy := _queued_note(conn, st, message_id):
            return _only_you(_busy_note_message(busy))
        return _modal(message_id, st["draft_id"], action)
    elif action == "retry" and kind == IMAGE:
        if busy := _queued_note(conn, st, message_id):
            return _only_you(_busy_note_message(busy))
        st["note"] = {"id": (st.get("note") or {}).get("id", 0) + 1, "kind": "retry", "text": ""}
        _save(conn, message_id, st)
        return _only_you("🔄 Đã nhận. ⏳ Khoảng 1–3 phút nữa ảnh AI mới sẽ hiện trong bài này.")
    elif action in ("vretry", "vretry_pick") and kind == IMAGE:
        picked = value or next(iter(data.get("values") or []), "")
        if not str(picked).isdecimal():
            return _only_you("Nút này không còn dùng được.")
        if busy := _queued_note(conn, st, message_id):
            return _only_you(_busy_note_message(busy))
        page = int(picked)
        st["note"] = {"id": (st.get("note") or {}).get("id", 0) + 1, "kind": "vretry", "page": page, "text": ""}
        _save(conn, message_id, st)
        return _only_you(f"🔄 Đã nhận vẽ lại Trang {page}. ⏳ Khoảng 1–3 phút nữa ảnh mới sẽ hiện trong bài này.")
    elif action in ("vedit", "vedit_pick") and kind == IMAGE:
        picked = value or next(iter(data.get("values") or []), "")
        if not str(picked).isdecimal():
            return _only_you("Nút này không còn dùng được.")
        if busy := _queued_note(conn, st, message_id):
            return _only_you(_busy_note_message(busy))
        return _modal(message_id, st["draft_id"], "vedit", page=int(picked))
    else:
        return _only_you("Nút này không còn dùng được.")
    _save(conn, message_id, st)
    return {"type": 7, "data": {"components": _redraw(st)}}  # 7 = update the card in place


def _wish_tap(conn, wish_id: int, action: str, value: str, data: dict,
              wish_thread_id: str | None = None) -> dict:
    """The wish post: "open" -> the pop-up, "wish" -> pop-up sent, "pick" -> one of the offered products."""
    from babebasket import wishes

    if action == "open":
        title, label, example = WISH_FORM
        return {"type": 9, "data": {
            "custom_id": _id(ASK, 0, "wish"), "title": title,
            "components": [{"type": 1, "components": [{
                "type": 4, "custom_id": "text", "label": label, "style": 2, "required": True,
                "max_length": NOTE_MAX, "placeholder": example}]}]}}
    if action == "wish":
        text = _modal_text(data)
        if not text:
            return _only_you("Chưa có nội dung.")
        wishes.record(conn, text)
        where = f"trong <#{wish_thread_id}>" if wish_thread_id else "trong bài yêu cầu"
        return _only_you(f"Đã nhận: «{text[:100]}». ⏳ Khoảng 1 phút nữa các lựa chọn sẽ hiện {where}.")
    if action == "pick":
        row = wishes.get(conn, wish_id)
        if not row:
            return _only_you("Yêu cầu này đã xử lý xong.")
        n = len(json.loads(row["options"] or "[]"))
        index = int(value or 0)
        wishes.choose(conn, wish_id, index)
        row = wishes.get(conn, wish_id)
        picks = wishes.picked(conn, wish_id)
        settled = row["status"] != "offered"
        if not settled or picks or row["chosen"] == 0:
            return {"type": 7, "data": {"components": wishes.offer_components(wish_id, n, picked=picks, done=settled)}}
        return _only_you("Yêu cầu này đã xử lý xong.")
    return _only_you("Nút này không còn dùng được.")


def _repost_tap(conn, repost_id: int, action: str, message_id: str) -> dict:
    """One tap on a daily repost suggestion card: "repost" -> queue a new draft, "skip" -> cooldown."""
    from babebasket import coupons, repost

    row = repost.get(conn, repost_id)
    if not row:
        return _only_you("Gợi ý này không còn tồn tại.")
    if row["message_id"] and message_id and str(row["message_id"]) != message_id:
        return _only_you("Gợi ý này đã cũ.")
    if action == "repost":
        repost.decide(conn, repost_id, "chosen")
    elif action == "skip":
        repost.decide(conn, repost_id, "skipped")
    else:
        return _only_you("Nút này không còn dùng được.")
    row = repost.get(conn, repost_id)
    if row["message_id"] and str(row["message_id"]) == (coupons._kv(conn, "dashboard_post") or ""):
        from babebasket import wishes

        return {"type": 7, "data": {"components": wishes.ask_components() + repost.dashboard_rows(conn)}}
    return {"type": 7, "data": {"components": repost.suggestion_components(repost_id, row["status"])}}


def _modal_text(data: dict) -> str:
    for row in data.get("components") or []:
        for field in row.get("components") or [row.get("component") or {}]:
            if field.get("custom_id") == "text":
                return (field.get("value") or "").strip()[:NOTE_MAX]
    return ""


def _queued_note(conn, st: dict, message_id: str) -> dict | None:
    """The card's current note if `check` has not picked it up yet."""
    note = st.get("note")
    if not note:
        return None
    row = conn.execute("SELECT payload FROM drafts WHERE id = ?", (st["draft_id"],)).fetchone()
    seen = json.loads(row["payload"]).get("note_seen") if row else None
    if note_key(message_id, note) != str(seen):
        return note
    return None


def _busy_note_message(note: dict) -> str:
    if note.get("page") is not None:
        return f"⏳ Đang chờ xử lý Trang {note['page']}. Đợi ảnh mới hiện rồi bấm tiếp nha."
    what = "đổi chữ" if note.get("kind") == "text" else "ảnh chính"
    return f"⏳ Đang chờ xử lý {what}. Đợi ảnh mới hiện rồi bấm tiếp nha."


def _current(conn, st: dict, message_id: str) -> bool:
    """Taps count only on the card `check` is waiting on (not an old image version, not a finished draft)."""
    row = conn.execute("SELECT status, discord_message_id, payload FROM drafts WHERE id = ?",
                       (st["draft_id"],)).fetchone()
    if not row:
        return False
    if st["kind"] == CAPTION:
        return row["status"] == "pending" and str(row["discord_message_id"]) == str(message_id)
    payload = json.loads(row["payload"])
    return row["status"] == "image_pending" and str(payload.get("image_message_id")) == str(message_id)
