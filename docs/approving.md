# Approving in Discord

How the owner reviews each post. Back to the [README](../README.md).

Two steps per post, so no paid AI image is made for a post you reject.

**1. Caption card** (the store's packshot, prices, rating, review summary, label texts, 4 captions):

- 1️⃣–4️⃣ to pick the caption (no number = caption 1)
- 🏪 🎨 🤲 🫧 to pick the image style before approving (see [Kiểu ảnh](#kiểu-ảnh))
- ✅ to approve, ❌ to reject
- 📷 to change the product photo before ✅. After the bot prompts you, send a photo, paste an image link,
  or type the shop photo number (for example, `2`). With several drafts waiting, reply to the prompt
  for the draft you want to change. For a shampoo and conditioner pair, add `xả` to change the
  conditioner photo. You can also reply directly to the caption card with a photo, link, or `ảnh 2`.
  If you already tapped ✅, the bot waits up to 10 minutes for the replacement.

**2. Image card**, sent in its own thread under the caption card on the next `check` (≤1 min).
The card shows the image version and the latest edit. When a new version arrives, the old card points to it.

- ✅ Queue the current version for posting.
- ❌ Drop the draft. This takes priority over other actions.
- ✍️ Type what to change in the thread, e.g. “sản phẩm to hơn, nền sáng hơn”. A written edit
  takes priority over ✅. Thread cards have no ✏️ (typing is the edit); old main-channel cards keep ✏️ as a reminder.
- 🔤 On K0, tap 🔤 and type the new words to reuse the same scene without an AI call.
  The first line is the title. Up to three more lines replace the points.
- 📷 Send an image to the thread to add it to the set. Use the photo picker to choose which
  supporting photos to publish.

Existing image cards without a thread and cards that fall back to the main channel use the reply flow.
The bot needs **Create Public Threads**, **Send Messages in Threads**, and **Message Content Intent**
(Discord Developer Portal → your app → Bot → Privileged Gateway Intents).

Publishing progress goes to the draft thread. If `[discord].posted_channel_id` is set, the bot sends one
summary to **#posted** with the caption choice, image version, and links or errors for each enabled
platform. A reply on the caption card points to **#posted**. The bot tries to archive the thread
after publishing or rejection.

### Review forum

With `[discord] forum_channel_id` set, every new draft is a post in that forum instead of a card in the approval
channel. The post's first message is the caption card; the image card and its edits follow inside the same post.
The post's tag shows where the draft is: 🕐 Chờ duyệt, 🖼️ Chờ ảnh, 📦 Trong kho, ✅ Đã đăng, ⚠️ Lỗi đăng,
❌ Đã bỏ. A post is archived as soon as the reviewer has nothing left to tap (in the queue, or finished), so the
open list is only the work still to do; archived posts are under **Older posts**. The forum lists the newest post
first, as a grid of product photos (phone-friendly). A pinned **📊 Tổng quan** post is edited in place with the
counts and the publish queue. Short acks and hints ("Đã nhận…", "rejected", "…nha") are deleted after
`notice_ttl_seconds` (120). Run `python3 -m babebasket forum-setup` once: it adds the tags, the guide text and
the layout (the bot needs **Manage Channel** and **Manage Threads** on the forum). Drafts already in the approval
channel finish there.

The approval channel becomes the notification feed: one line per batch of new posts, with links. Turn on phone
notifications for that channel and the `posted` channel only; the forum itself can stay muted.

#### Buttons

With `[discord] buttons = true`, the cards carry buttons instead of reactions: caption number, image style,
📷 Đổi ảnh SP, ✅ Duyệt, ❌ Bỏ on the caption card; ✅ Vào kho, ❌ Bỏ, ✏️ Sửa ảnh, 🔤 Đổi chữ on the image card.
A tap turns the chosen button coloured at once; ✏️ and 🔤 open a small form for the change. `check` acts on the
taps within a minute, as it did with reactions. Typing in the post still works for edits and photos.

Buttons need the always-on bot (`scripts/install_bot_agent.sh`, LaunchAgent `com.babebasket.bot`, logs in
`data/logs/bot.out`). If it is down, Discord shows "This interaction failed": tap again once it is back.
Without buttons, a forum post's first message shows only 7 reactions, so the style emojis sit on a second
message right under the card.

### Publish queue

With `[schedule] enabled = true`, a ✅ on the image card does not post at once. The draft gets a slot, the bot
replies "đã vào kho chuẩn bị đăng, dự kiến đăng lúc HH:MM", and `check` posts it when the slot comes.
Slots are at least `min_gap_minutes` (10) after the previous slot, plus a random extra up to `max_gap_minutes`,
inside `window_start`–`window_end` (Berlin time). Posts that do not fit roll over to the next morning, and an
overdue backlog still goes out one at a time, at least the minimum gap apart. `python3 -m babebasket queue`
lists what is waiting. Drafts without a slot (and `enabled = false`) post immediately as before.

### Product facts under the post (Threads, Facebook)

With `info_comment = true` under `[threads]` and `[facebook]`, right after a draft goes live the bot comments under
it with the image labels plus the pack size from the product name ("Ủ tóc Gliss Total Repair 1 Phút – 200ml",
then one point per line). The caption card shows that text as "💬 Bình luận dưới bài (Threads, Facebook)" before
✅. Each comment is tried once: if it fails (Threads token without `threads_manage_replies`, Page token without
`pages_manage_engagement`), the post stays published and the draft thread says why.

Drafts move from `pending` to `approved` (caption), `image_pending`, then `ready` (image).
For thread drafts, the final status is `published` when every enabled platform succeeds or
`publish_failed` if any platform fails permanently.

### Kiểu ảnh

Tap one style button (or style emoji) on the caption card before ✅. The approval reply confirms the style.
If you tap several, the bot uses the first one in this list.
On an older card, add a style emoji as a reaction yourself.

- 🏪 **K0 · In the store** (default) shows the product in a drugstore aisle with the title, points, and logo.
- 🎨 **K1 · Flat lay** shows the product on a pastel surface with a few small props.
- 🤲 **K3 · Close-up hand** shows the product held against a soft studio gradient.
- 🫧 **K4 · Texture** shows the product on a marble or pastel surface. A real shop photo of the contents is required for a swatch.

K1, K3, and K4 get the round logo only. The plain fallback image keeps the usual text and logo.

### Bộ ảnh của bài

Ảnh chính đứng đầu. Bot dùng quy tắc khớp đầu tiên trong `[[photos.rule]]` để chọn ảnh thật từ shop.

| Sản phẩm | Ảnh phụ theo thứ tự ưu tiên | Tổng ảnh tối đa |
|---|---|---|
| Bộ quà tặng | Ảnh gốc của shop, ảnh các món bên trong bộ | 3 |
| Đồ trang điểm | Màu trên môi, màu trên da, bảng màu, ảnh khi dùng, ảnh chất sản phẩm | 4 |
| Kem và các danh mục trong cấu hình | Ảnh chất sản phẩm | 2 |
| Nước hoa | Ảnh gốc của shop | 2 |
| Thực phẩm bổ sung | Ảnh nhãn thành phần, dinh dưỡng hoặc liều dùng | 2 |
| Cặp gội xả và các sản phẩm còn lại | — | 1 |

🏪 K0, 🎨 K1 và 🤲 K3 chỉ vẽ bao bì đóng. 🫧 K4 chỉ vẽ chất sản phẩm khi có ảnh thật của đúng sản phẩm
và đúng màu để đối chiếu. Khi thiếu ảnh thật, K4 chỉ vẽ sản phẩm trên nền marble hoặc pastel.

Bảng ảnh nằm ngay dưới thẻ ảnh. Bấm số của những ảnh bạn muốn đăng kèm hoặc bấm lại để bỏ chọn.
Khi không bấm số nào, bot dùng bộ ảnh đã tự chọn. Bấm 0️⃣ nếu chỉ muốn đăng ảnh chính.
Bấm 📷 để thêm ảnh của bạn, rồi kéo thả ảnh vào kênh sau khi bot nhắc. Bot cập nhật thẻ ảnh trong khoảng
1 phút. Kiểm tra bộ ảnh trên thẻ rồi bấm ✅.

### Old cards expire

A caption or image card that waits longer than `[discord] expire_after_days` (default 3) without a
decision is closed as `expired` on the next `check` and is no longer read; its thread is archived.
Approved and ready drafts never expire. Set it to 0 to turn this off.
