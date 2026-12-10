"""Ask a Gemini image model to put a shop packshot in the chosen photo scene.

With `feedback` and a `previous` scene, the model edits that scene as the owner asked
instead of starting over (the ✏️ edit = reply flow on the Discord image card).

Returns the generated image bytes, or None on any failure: the caller then uses the
plain fallback scene. The model never writes text on the image; postimage.py does that.
"""

from __future__ import annotations

import base64
import re
import sys
from typing import Callable

from babebasket.config import secret
from babebasket.http import request_json
from babebasket.llm import OPENROUTER_URL

STYLES = ("k0", "k1", "k3", "k4")
PACKAGING_RULES = """- The product must look exactly like the attached image: same shape, colours, brand, logo and label text. \
Do not redesign, translate or invent anything on the packaging. Exactly as many items as in the attached image.
- Product sharp, front label facing the camera and readable, fully visible, not cropped."""
NO_ADDED_TEXT = "- Do not add any text, captions, stickers, logos, watermarks or price tags."
TEXT_SPACE = "- Keep the top 20% and the bottom 24% of the image calm, because text will be added there later.\n"
CLOSED_PACKAGING = ("- Show only the CLOSED packaging. Never show the product opened, applied, dripping or swatched. "
                    "No cream, gel, colour on skin or lips, smears or drops of the product's contents. "
                    "Contents visible through the closed packaging must match the official photo exactly.")
REAL_SWATCH = ("- The {position} attached image is a real photo of this product's contents. The swatch next to the "
               "product must copy its colour, shade, thickness, finish and texture exactly. Do not invent another "
               "colour or texture. Show a single swatch on the surface, with no product applied to skin or lips. "
               "Keep the packaging closed and match any contents visible through it to the official photo.")

PROMPT = """Create a vertical 4:5 photo for an Instagram post of a small German drugstore reseller.

Use the product in the attached image: {product}.
Scene: the hand of a young East/Southeast Asian woman holds this exact product up close, \
in the aisle of a German drugstore (dm/Rossmann style), shelves with products softly blurred behind, \
bright natural store light, realistic smartphone photo, shallow depth of field.
The hand is small and slim, like a petite Vietnamese woman's: about 16 cm from wrist to fingertip, \
palm about 7 cm wide, natural short nails, no jewellery.{size}

Hard rules:
{packaging_rules}
""" + CLOSED_PACKAGING + """
- Put the product in the CENTRE of the image horizontally. It fills about 45-55% of the image width \
and sits between about 22% and 74% of the image height.
- Keep the top 20% and the bottom 24% of the image calm (soft blurred shelf, no busy details), \
because text will be added there later.
- Use bright, neutral cool-white daylight white balance with NO yellow, orange or warm cast. Keep colours \
true to the attached packshot. Light the product evenly and brightly so it stands out from the background, \
never dark or underexposed. Make it look like a real smartphone photo a shop owner took, with natural skin \
texture, not glossy CGI or over-smoothed.
{no_added_text}"""


EDIT_PROMPT = """Edit the FIRST attached image, a product photo for an Instagram post of a small German \
drugstore reseller. The shop owner asks for these changes:

"{feedback}"

Apply those changes and keep everything else the same.

Hard rules (they win over any request above):
- The product must look exactly like the SECOND attached image (the original packshot): same shape, \
colours, brand, logo and label text. Do not redesign, translate or invent anything on the packaging.
- Show exactly as many items as in the original packshot, keeping their true relative sizes.
- Product sharp, front label facing the camera, fully visible, not cropped, centred horizontally.
{contents_rule}
{text_space}{no_added_text}
- Vertical 4:5 photo."""

PAIR_SCENE_NOTE = (
    "\n\nThe attached image shows TWO products: a shampoo and its matching conditioner, sold as a set. "
    "Show BOTH: two hands of the same woman, each holding one closed bottle side by side, both front labels "
    "fully visible and unchanged. Two bottles, not one. Keep their true relative sizes (as in the attached image; "
    "a 1,000 ml bottle is far bigger than a 200 ml one). Together they take the central product area described above."
)


# K1 diagonal flat lay from Lab D.
PROMPT_K1 = """Create a vertical 4:5 photo for an Instagram post of a small German drugstore reseller.

Use the product in the attached image: {product}.
Scene: a styled top-down flat lay shot CLOSE UP, camera low above the product so the product is \
BIG and clearly the hero of the photo. The product lies on a smooth seamless surface, rotated diagonally \
about 30 degrees. The background is a soft pastel colour taken from the product's own packaging \
(for example light blue for a blue label, blush pink for a pink one, deep navy for a navy tin). \
{props} Soft diffused daylight from the upper left, gentle natural shadow, \
realistic high-end product photography, slightly saturated colours.

Hard rules:
{packaging_rules}
""" + CLOSED_PACKAGING + """
- SIZE: the product is large. It fills about 60-70% of the image width (a tall bottle or tube instead \
fills about 70-80% of the image height). A small product far away on a big empty background is wrong.
- Put the product exactly in the CENTRE of the image, horizontally and vertically. \
{props_rule}
- No hands, no people.
{no_added_text}"""

# Owner 2026-12-09: the flat lay shows what the product smells of (orange cream -> oranges, orchid -> orchids,
# cookie scent -> cookies) instead of random petals.
# 2026-12-10: lemon slices in all four corners looked staged and "very AI"; and every old flat lay was the same
# recipe (towel left, petals right, droplets). So each product gets its own set-up, picked from its id: the same
# product always looks the same (edits, the pages of one post), different products look different.
K1_SETUPS = [
    "a corner of a soft folded linen towel at one edge and a few water droplets",
    "soft dappled sunlight with leaf shadows falling across the surface from one side",
    "a small matte ceramic dish beside the product, partly out of frame",
    "a loosely draped piece of silk in a matching tone, under one end of the product",
    "a textured handmade-paper surface and one small sprig of dried flowers near one edge",
    "a glass of water partly out of frame at one side, its soft light caustics on the surface",
    "two or three smooth natural pebbles grouped together at one side",
    "a soft window-light shadow across one side of the surface and a few water droplets",
]
K1_SPOTS = ["near the top edge", "near the bottom edge", "on the left side", "on the right side",
            "in one top corner", "in one bottom corner"]
K1_PROPS = ("Set: {setup}. Keep it simple, real and quiet, like a stylist's editorial photo, most of the background "
            "left empty, in soft colours that go with the packaging.{scent}")
# 2026-12-10: the cookie test showed five kinds of crumbs and pebbles; the owner wants the scent's one real thing,
# whole and easy to see ("cả bánh quy hoặc bánh quy cắn dở"), and nothing that clashes with food.
K1_SCENT = (" Show what the product smells of, placed {spot}: {hero}. Make it clearly recognisable: real, whole and "
            "in focus (a whole cookie or one with a bite taken out, a whole fruit or a clean slice, a whole flower), "
            "not crumbs or scattered bits.{more} Nothing else edible.")
K1_MORE = " Next to it, smaller: {items}."
K1_PROPS_RULE = ("Place things casually and ASYMMETRICALLY: different sizes and distances, some partly cut off by "
                 "the frame. NOT one in every corner, NOT mirrored, NOT a frame or pattern around the product. "
                 "Props are small, never cover or touch the label and never compete with the product.")


NOT_WITH_FOOD = ("pebbles",)   # stones next to a cookie or fruit look wrong


def k1_props(product: dict, scent: list[str] | None = None) -> str:
    """The flat lay's props for this product: its own set-up and, if the name gives a scent, that one thing."""
    import zlib

    key = str(product.get("mood_seed") or product.get("product_id") or product.get("name") or "")
    n = zlib.crc32(key.encode())
    setups = K1_SETUPS
    if scent and any(not any(word in prop for word in NON_FOOD) for prop in scent):
        setups = [x for x in K1_SETUPS if not any(word in x for word in NOT_WITH_FOOD)]
    setup = setups[n % len(setups)]
    spot = K1_SPOTS[(n // len(K1_SETUPS)) % len(K1_SPOTS)]
    hint = ""
    if scent:
        more = K1_MORE.format(items=", ".join(scent[1:])) if len(scent) > 1 else ""
        hint = K1_SCENT.format(hero=scent[0], more=more, spot=spot)
    return K1_PROPS.format(setup=setup, scent=hint)


# (pattern, prop). Checked on the product name first, then the shop text. First match per prop wins.
SCENT_PROPS = [
    (r"granatapfel|pomegranate", "pomegranate halves and seeds"),
    (r"zitrone(?!nsäure)|lemon|limette|\blime", "fresh lemon and lime slices"),
    (r"orange(?!nhaut)|mandarin|zitrus|citrus|clementine|grapefruit|yuzu", "fresh orange and mandarin slices"),
    (r"erdbeer|strawberr", "fresh strawberries"),
    (r"himbeer|raspberr", "fresh raspberries"),
    (r"heidelbeer|blaubeer|blueberr|cranberr|\bbeeren?\b|\bberry\b|\bberries\b", "mixed fresh berries"),
    (r"kirschblüte|cherry blossom|sakura", "cherry blossom branches"),
    (r"kirsche(?!nblüte)|cherry(?! ?blossom)", "fresh cherries"),
    (r"pfirsich|peach|aprikose|apricot", "peach and apricot halves"),
    (r"mango|maracuja|passionsfrucht|passion ?fruit|ananas|pineapple|papaya", "tropical fruit slices (mango, passion fruit)"),
    (r"wassermelone|watermelon", "watermelon slices"),
    (r"kokos|coconut", "coconut halves"),
    (r"(?<!granat)apfel|\bapple", "apple slices"),
    (r"litschi|lychee", "lychees"),
    (r"feige|\bfig\b", "fresh figs"),
    (r"vanill", "vanilla pods and vanilla flowers"),
    (r"schoko|chocolate|kakao|cocoa", "chocolate pieces and cocoa beans"),
    (r"cookie|keks|biscuit", "one or two whole cookies, one with a bite taken out"),
    (r"\bcake|kuchen|cupcake|muffin", "a small cupcake"),
    (r"macaron", "a few macarons"),
    (r"karamell|caramel|toffee", "a few caramel pieces"),
    (r"zuckerwatte|cotton candy|candy|bonbon|marshmallow|praline|dessert", "a few sweets"),
    (r"honig(?!melone)|honey(?! ?melon)", "a piece of honeycomb and a honey dipper"),
    (r"mandel|almond", "almonds"),
    (r"pistazie|pistachio", "pistachios"),
    (r"zimt|cinnamon", "cinnamon sticks"),
    (r"kaffee|coffee", "coffee beans"),
    (r"\brosen?\b|wildrose|rosenduft|rosenblüte|rosenöl|\broses?\b", "roses and rose petals"),
    (r"orchidee|orchid", "orchid flowers"),
    (r"lavendel|lavender", "lavender sprigs"),
    (r"jasmin", "jasmine flowers"),
    (r"pfingstrose|peony|peonies", "peonies"),
    (r"lotus", "lotus flowers"),
    (r"magnolie|magnolia", "magnolia flowers"),
    (r"kamille|chamomile", "chamomile flowers"),
    (r"calendula|ringelblume", "calendula flowers"),
    (r"hibiskus|hibiscus", "hibiscus flowers"),
    (r"aloe", "fresh aloe vera leaves"),
    (r"gurke|cucumber", "cucumber slices"),
    (r"minze|\bmint|menthol", "fresh mint leaves"),
    (r"grüne[rnm]? tee|green tea|matcha", "green tea leaves"),
    (r"rosmarin|rosemary", "rosemary sprigs"),
    (r"ingwer|ginger", "fresh ginger root"),
    (r"eukalyptus|eucalyptus", "eucalyptus branches"),
    (r"sanddorn|sea buckthorn", "sea buckthorn berries"),
    (r"\boliven?\b|olive", "olives and an olive branch"),
    (r"avocado", "avocado halves"),
    (r"hafer|\boats?\b", "oats"),
]
NON_FOOD = ("flower", "blossom", "rose", "orchid", "lavender", "peon", "aloe", "mint", "tea leaves", "rosemary",
            "eucalyptus", "olive branch", "oats")
SCENT_PROPS = [(re.compile(pattern, re.I), prop) for pattern, prop in SCENT_PROPS]
MAX_SCENT_PROPS = 2
COOKIE, CHOCOLATE = "one or two whole cookies, one with a bite taken out", "chocolate pieces and cocoa beans"


def scent_props(product: dict, detail: dict | None = None) -> list[str]:
    """Things to show next to the product in the flat lay: what its name (else its shop text) says it smells of.

    'Handcreme Orange & Vanille' -> ['fresh orange and mandarin slices', 'vanilla pods and vanilla flowers'].
    The shop text counts only when the name names nothing; at most MAX_SCENT_PROPS, the first is the main one.
    [] when nothing is named (the plain props are used then)."""
    detail = detail or {}
    pair = product.get("pair") or {}
    texts = [f"{product.get('name') or ''} {pair.get('name') or ''}",
             " ".join(detail.get("features") or []), " ".join(detail.get("claims") or []),
             detail.get("description") or ""]
    found: list[str] = []
    for text in texts:
        # In shop text a word next to "Duft"/"duftet" (Zitrusduft, Duft von Vanille) is the scent; an oil is not.
        hits = sorted((not re.search(r"duft", text[max(0, m.start() - 25):m.end() + 25], re.I), m.start(), prop)
                      for rx, prop in SCENT_PROPS if (m := rx.search(text)))
        for _, _, prop in hits:
            if prop not in found:
                found.append(prop)
        if found:  # the name already says it: words deep in the description (oils, extracts) stay out
            break
    if COOKIE in found and CHOCOLATE in found:  # "Dark Chocolate Cookie" is one cookie, not two things
        # Owner 2026-12-10: a chocolate cookie is a cocoa-dough cookie, NOT a golden chocolate-chip cookie.
        name = f"{product.get('name') or ''} {pair.get('name') or ''}"
        if re.search(r"chip", name, re.I):
            cookie = "one or two whole chocolate-chip cookies, one with a bite taken out"
        elif re.search(r"dark|zartbitter|dunkle", name, re.I):
            cookie = ("one or two whole DARK chocolate cookies, one with a bite taken out: deep dark-brown cocoa "
                      "dough with dark chocolate chunks, not a golden chocolate-chip cookie")
        else:
            cookie = ("one or two whole chocolate cookies, one with a bite taken out: brown cocoa dough, "
                      "not a golden chocolate-chip cookie")
        found = [cookie if p == COOKIE else p for p in found if p != CHOCOLATE]
    return found[:MAX_SCENT_PROPS]


PAIR_SCENE_NOTE_K1 = (
    "\n\nThe attached image shows TWO products: a shampoo and its matching conditioner, sold as a set. "
    "Show BOTH closed bottles, lying next to each other on the surface, both front labels fully visible and "
    "unchanged. Two bottles, not one. Keep their true relative sizes as in the attached image. "
    "Together they take the central product area described above."
)

PROMPT_K3 = """Create a vertical 4:5 photo for an Instagram post of a small German drugstore reseller.

Use the product in the attached image: {product}.
Scene: a close-up of a young East/Southeast Asian woman's small, slim hand holding the product up, \
with natural short nails and no jewellery.{size}
Use a smooth, soft colour-gradient studio background inspired by the packaging: warm orange for a \
yellow label, light blue for a blue label, or rose for a pink label. Use soft studio light for a \
high-end, realistic product photo.

Hard rules:
{packaging_rules}
""" + CLOSED_PACKAGING + """
- Keep the product large and centred, about 55-65% of the image width, with a sharp label.
{no_added_text}"""

PAIR_SCENE_NOTE_K3 = (
    "\n\nShow the shampoo and its matching conditioner side by side: two hands of the same woman, each holding one "
    "closed bottle. Two bottles, not one. Keep their true relative sizes as in the attached image."
)

PROMPT_K4 = """Create a vertical 4:5 photo for an Instagram post of a small German drugstore reseller.

Use the product in the attached image: {product}.
Scene: a top-down or slightly angled shot with the product standing or lying on a light marble or \
pastel surface. Keep the product large and centred.{texture_scene}

Hard rules:
{packaging_rules}
{contents_rule}
{no_added_text}"""

PAIR_SCENE_NOTE_K4 = (
    "\n\nShow both closed bottles side by side. Two bottles, not one. "
    "Keep their true relative sizes as in the attached image. If a real contents reference is attached, "
    "it is for the first product only. Never show the second product's contents outside its packaging."
)

STYLE_PROMPTS = {
    "k0": (PROMPT, PAIR_SCENE_NOTE),
    "k1": (PROMPT_K1, PAIR_SCENE_NOTE_K1),
    "k3": (PROMPT_K3, PAIR_SCENE_NOTE_K3),
    "k4": (PROMPT_K4, PAIR_SCENE_NOTE_K4),
}


def resolve_style(image_cfg: dict, style: str | None = None) -> str:
    if style is None:
        style = image_cfg.get("default_style") or image_cfg.get("style") or "k0"
    return style if style in STYLES else "k0"


def has_text(style: str) -> bool:
    return style == "k0"


def _volume_ml(name: str) -> float | None:
    """'…, 1.000 ml' -> 1000; '…, 1 l' -> 1000; '…, 50 g' -> 50 (grams treated like ml)."""
    m = re.search(r"(\d[\d.,]*)\s*(ml|l|g)\b", name or "", re.I)
    if not m:
        return None
    num = m.group(1)
    num = num.replace(".", "") if re.fullmatch(r"\d{1,3}(\.\d{3})+", num) else num.replace(",", ".")
    try:
        value = float(num)
    except ValueError:
        return None
    return value * 1000 if m.group(2).lower() == "l" else value


# How big a product of that amount looks next to a ~16 cm hand. Heights only for bottles:
# jars and tubes keep the shape of the packshot.
SIZE_GUIDE = [
    (60, "small: it fits inside the hand"),
    (160, "about hand-sized"),
    (320, "medium: a bottle of this size is a bit taller than the hand (about 17-20 cm)"),
    (600, "large: a bottle of this size is clearly taller than the hand (about 21-24 cm); "
          "a jar of this size is wider than the small palm"),
    (10**9, "very big and heavy, around 1 kg: a bottle of this size is about 26-29 cm tall, much taller "
            "than the small hand, held from the side or supported from below, and it looks heavy"),
]


def size_hint(name: str) -> str:
    ml = _volume_ml(name)
    if not ml:
        return ""
    amount = re.search(r"\d[\d.,]*\s*(ml|l|g)\b", name, re.I).group(0)
    desc = next(text for limit, text in SIZE_GUIDE if ml <= limit)
    return (f"\nTrue scale matters: the product holds {amount}, {desc}. "
            "Show it at its real size relative to the small hand; do not shrink it to fit the hand.")


FEEDBACK_NOTE = "\n\nThe shop owner also asks (the hard rules above still win): \"{feedback}\""
MAX_FEEDBACK_CHARS = 500


DESCRIBE_PROMPT = """You see the official photo of a drugstore product (or two products side by side).
An image model must reproduce the packaging EXACTLY in a new photo. Describe what it must get right.
Be concrete about whether the container is opaque or see-through: iridescent, pearlescent or metallic
finishes are usually OPAQUE coatings, not clear plastic.
For contents_visible, describe colour and texture only if visible in the official photo (e.g. through a transparent
bottle or tinted tube). Otherwise return "not visible". Never guess what is inside.
Return only JSON:
{"products": [{"container": "e.g. pump bottle / squeeze tube / flip-cap bottle / jar",
               "opacity": "opaque or transparent, and what that looks like",
               "body_colour_and_finish": "...", "cap_or_pump": "colour, material, shape",
               "label": "main colours and layout of the front label", "contents_visible": "...",
               "other": "anything distinctive"}]}"""

PACKAGING_NOTE = ("\n\nPackaging facts read from the real product photo. Reproduce them exactly; they "
                  "override any idea of what such a product usually looks like:\n{facts}")

CHECK_PROMPT = """The FIRST image is the official photo of the real product(s). The SECOND is an AI-made photo
that must show the same product(s). Compare the packaging: container shape, opaque vs transparent,
body colour and finish, cap/pump colour and shape, label layout, brand and product name.
Ignore background, hand, lighting, angle and size. Small blur is fine. Tiny small-print typos are
not worth flagging; wrong brand/product names are.
The AI photo is REQUIRED to show the product CLOSED (cap on, lid shut, applicator inside). The official photo may
show it opened (cap off, lipstick bullet or applicator out, pump open). Closed-vs-open, a cap placed on the product,
or a hidden bullet/applicator are NOT problems: never flag them; compare the visible packaging only.{facts}
{contents_check}
Return only JSON: {"match": true or false, "problems": ["short problem in Vietnamese", ...]}
Set "match" to false for any of the contents problems described above or a packaging difference a customer would notice."""


def _vision_json(prompt: str, images: list[bytes], cfg: dict, post: Callable[..., dict], api_key: str | None,
                 stage: str = "vision") -> dict:
    """Ask the text model (it reads images) a question about images; returns parsed JSON."""
    from babebasket import usage
    from babebasket.llm import DEFAULT_MAX_TOKENS, parse_json_reply

    content = [{"type": "text", "text": prompt}] + [
        {"type": "image_url", "image_url": {"url": f"data:{_mime(img)};base64," + base64.b64encode(img).decode()}}
        for img in images]
    reply = post(OPENROUTER_URL, method="POST", timeout=90, retries=1,
                 headers={"Authorization": f"Bearer {api_key or secret('OPENROUTER_API_KEY')}", "X-Title": "babe basket"},
                 body={"model": cfg.get("llm", {}).get("model", "google/gemini-3.8-flash"), "temperature": 0,
                       "max_tokens": cfg.get("llm", {}).get("max_tokens", DEFAULT_MAX_TOKENS),
                       "response_format": {"type": "json_object"}, **usage.REQUEST,
                       "messages": [{"role": "user", "content": content}]})
    usage.record(stage, reply, images_in=len(images))
    return parse_json_reply(reply["choices"][0]["message"]["content"])


def describe_packaging(packshot: bytes, cfg: dict, post: Callable[..., dict] = request_json,
                       api_key: str | None = None) -> str:
    """Concrete packaging facts for the image prompt, e.g. 'opaque iridescent pink bottle'. '' on failure."""
    try:
        data = _vision_json(DESCRIBE_PROMPT, [packshot], cfg, post, api_key, stage="packaging")
    except Exception as err:
        print(f"scene: packaging description failed: {err}", file=sys.stderr)
        return ""
    lines = []
    for i, prod in enumerate(data.get("products") or [], 1):
        if isinstance(prod, dict):
            facts = "; ".join(f"{k.replace('_', ' ')}: {v}" for k, v in prod.items() if v)
            lines.append(f"- product {i}: {facts}")
    return "\n".join(lines)[:1500]


def check_fidelity(packshot: bytes, generated: bytes, cfg: dict, post: Callable[..., dict] = request_json,
                   api_key: str | None = None, facts: str = "", *, style: str | None = None,
                   evidence: bytes | None = None) -> dict:
    """{'match': bool, 'problems': [...]} comparing the AI photo with the real product photos.
    If the check itself fails, returns match True with no problems (the owner still reviews the image)."""
    images = [packshot, generated]
    if resolve_style(cfg.get("image", {}), style) == "k4" and evidence:
        images.append(evidence)
        contents_check = ("The THIRD image is the real contents reference. Compare the AI swatch's colour, shade, "
                          "thickness, finish and texture against it. Flag differences, e.g. 'màu chất kem khác ảnh thật'. "
                          "Flag a missing swatch, invented contents anywhere else, applied product or opened packaging.")
    else:
        contents_check = ("Flag any opened packaging, visible swatch, applied product or product contents outside "
                          "the closed packaging, e.g. 'ảnh có vẽ chất/màu sản phẩm không có trong ảnh thật'. "
                          "Contents visible through closed packaging must match the official photo.")
    try:
        known = f"\nFacts about the real packaging (trust these over your reading of the first image):\n{facts}" if facts else ""
        prompt = CHECK_PROMPT.replace("{facts}", known).replace("{contents_check}", contents_check)
        data = _vision_json(prompt, images, cfg, post, api_key, stage="fidelity")
    except Exception as err:
        print(f"scene: fidelity check failed: {err}", file=sys.stderr)
        return {"match": True, "problems": [], "checked": False}
    problems = [str(p) for p in (data.get("problems") or []) if p][:4]
    match = data.get("match") is not False
    if not match and not problems:
        problems = ["ảnh AI khác bao bì thật"]
    return {"match": match,
            "problems": problems, "checked": True}


def _mime(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _image_from_reply(reply: dict) -> bytes | None:
    for choice in reply.get("choices") or []:
        for img in (choice.get("message") or {}).get("images") or []:
            url = (img.get("image_url") or {}).get("url", "")
            if url.startswith("data:") and "," in url:
                return base64.b64decode(url.split(",", 1)[1])
    return None


SHORT_RULES = ("\n\nThe product must look exactly like the attached image (same shape, colours, brand, logo and label "
               "text), sharp, centred and large, closed packaging only. No hands, no people, no added text.")


def generate(
    packshot: bytes,
    product: dict,
    cfg: dict,
    post: Callable[..., dict] = request_json,
    api_key: str | None = None,
    feedback: str = "",
    previous: bytes | None = None,
    facts: str = "",
    *,
    style: str | None = None,
    evidence: bytes | None = None,
    scent: list[str] | None = None,
) -> bytes | None:
    image_cfg = cfg.get("image", {})
    if not image_cfg.get("enabled", True):
        return None
    style = resolve_style(image_cfg, style)

    def data_url(img: bytes) -> str:
        return f"data:{_mime(img)};base64," + base64.b64encode(img).decode()

    feedback = " ".join((feedback or "").split())[:MAX_FEEDBACK_CHARS]
    pair = product.get("pair") or {}
    product_name = f"{product.get('brand', '')} {product.get('name', '')}".strip()
    if pair:
        product_name += f" + {pair.get('name', '')}"
    editing = bool(feedback and previous)
    tail = ""
    evidence = evidence if style == "k4" else None
    contents_rule = REAL_SWATCH.format(position="THIRD" if editing else "SECOND") if evidence else CLOSED_PACKAGING
    if editing:
        if not evidence:
            contents_rule += " Remove any existing swatch or exposed contents from the first image."
        text = EDIT_PROMPT.format(feedback=feedback, no_added_text=NO_ADDED_TEXT, contents_rule=contents_rule,
                                  text_space=TEXT_SPACE if has_text(style) else "")
        images = [previous, packshot]
    else:
        prompt, pair_note = STYLE_PROMPTS[style]
        size = size_hint(product.get("name", "")) if style in ("k0", "k3") and not pair else ""
        subject = "both closed bottles" if pair else "the product"
        props = k1_props(product, scent)
        text = prompt.format(product=product_name, size=size, packaging_rules=PACKAGING_RULES,
                             props=props, props_rule=K1_PROPS_RULE,
                             no_added_text=NO_ADDED_TEXT, contents_rule=contents_rule,
                             texture_scene=f" Show only {subject} with no swatch." if not evidence else "")
        if pair:
            text += pair_note
        tail = (pair_note if pair else "")   # what a shortened prompt must still say
        images = [packshot]
    if evidence:
        images.append(evidence)
    if feedback and not editing:
        text += FEEDBACK_NOTE.format(feedback=feedback)
        tail += FEEDBACK_NOTE.format(feedback=feedback)
    plain_text = text   # without the packaging facts: Gemini erred on that block for some packs (#322, 2026-12-10)
    if facts:
        text += PACKAGING_NOTE.format(facts=facts)
    if image_cfg.get("backend", "openrouter") == "gemini_web":  # free: the owner's Gemini in Chrome
        from babebasket import gemini_web

        ratio = gemini_web._cfg(cfg)["ratio"]
        image = gemini_web.generate_image(images, text.replace("4:5", ratio), cfg)
        if image is None and gemini_web.last_soft and not editing:
            # "I encountered an error doing what you asked" / "I'm having a hard time fulfilling your request":
            # Gemini's per-request error. A shorter prompt often goes through (#322: with the packaging-facts block
            # it failed, without it the same pack drew in 95 s). Step down: no facts, then the scene + short rules.
            # The fidelity check still compares the result with the real pack.
            steps = [plain_text] if plain_text != text else []
            if not evidence and not editing:   # a swatch photo or an edit needs the full rules: no short step for them
                rules = SHORT_RULES.replace("No hands, no people, no added text.", "No added text.") if style in ("k0", "k3") else SHORT_RULES
                steps.append(plain_text.split("\n\nHard rules:")[0] + rules + tail)
            for step in steps:
                image = gemini_web.generate_image(images, step.replace("4:5", ratio), cfg)
                if image is not None or not gemini_web.last_soft:
                    break
        return image
    from babebasket import usage

    content = [{"type": "text", "text": text}] + [
        {"type": "image_url", "image_url": {"url": data_url(img)}} for img in images]
    body = {
        **usage.REQUEST,
        "model": image_cfg.get("model", "google/gemini-3.1-flash-image"),
        "modalities": ["image", "text"],
        "messages": [{"role": "user", "content": content}],
    }
    try:
        reply = post(
            OPENROUTER_URL,
            method="POST",
            headers={"Authorization": f"Bearer {api_key or secret('OPENROUTER_API_KEY')}", "X-Title": "babe basket"},
            body=body,
            timeout=180,
            retries=1,
        )
    except Exception as err:  # network, HTTP, JSON: all mean "use the fallback"
        print(f"scene: request failed: {err}", file=sys.stderr)
        usage.record("image_edit" if feedback else "image", None, model=body["model"], error=str(err),
                     images_in=len(content) - 1)
        return None
    usage.record("image_edit" if feedback else "image", reply, model=body["model"], images_in=len(content) - 1)
    image = _image_from_reply(reply or {})
    if image is None:
        text = ((reply or {}).get("choices") or [{}])[0].get("message", {}).get("content", "")
        print(f"scene: no image in reply: {str(text)[:160]}", file=sys.stderr)
    return image


# --- supporting shop photos ---------------------------------------------------------------
PHOTO_TYPES = ("product_hero", "product_detail", "shade_range", "skin_swatch", "lip_swatch", "texture",
               "application", "contents", "label", "duplicate", "irrelevant", "uncertain")
SHADE_PHOTO_TYPES = ("lip_swatch", "skin_swatch", "texture", "application")
SUPPORT_PROMPT = """These photos come from the shop page of one product: {product}.
Label every photo, numbered in the order given (1 = first photo). Types:
product_hero (the pack itself), product_detail (close-up of the pack or applicator), shade_range (many shades
side by side), skin_swatch (colour on arm/hand skin), lip_swatch (colour on lips), texture (the product itself
smeared or close up), application (a person wearing or applying it), contents (the items inside this set or kit laid out),
label (readable ingredient, nutrition or dosage panel), duplicate (same as an earlier photo), irrelevant (logos,
unrelated text, unrelated product), uncertain.
For swatch, texture and application photos, say whether they show the contents of THIS exact product ({shade}):
true (confirmed same product and shade, even if the shade is unnamed), false (another product or shade),
or null (cannot tell). Being in this gallery alone is not proof that the contents match.
Reply with JSON only: {{"photos": [{{"i": 1, "type": "...", "this_shade": true}}]}}"""


def shade_of(name: str) -> str:
    """'Lipgloss Lifter Gloss 005 Petal, 5,4 ml' -> '005 Petal'; '' when the name has no shade number."""
    m = re.search(r"\b(\d{2,3}[A-Za-z]?(?:\s+[A-ZÄÖÜ][\wäöüß-]*){0,3})\s*,", name or "")
    return m.group(1).strip() if m else ""


def classify_gallery(product: dict, cfg: dict, fetch: Callable[[str], bytes], post: Callable[..., dict] = request_json,
                     api_key: str | None = None) -> list[dict]:
    """Classify the extra shop photos in gallery order in one vision call. The first photo is the packshot."""
    photos = (product.get("gallery") or [])[1:]
    if not photos:
        return []
    images = [fetch(small_jpg(url, 400)) for url in photos]
    prompt = SUPPORT_PROMPT.format(product=f"{product.get('brand', '')} {product.get('name', '')}",
                                   shade=shade_of(product.get("name", "")) or "shade not named")
    data = _vision_json(prompt, images, cfg, post, api_key, stage="gallery")
    classified = {}
    for item in data.get("photos") or []:
        if not isinstance(item, dict):
            continue
        try:
            i = int(item.get("i")) - 1
        except (TypeError, ValueError):
            continue
        kind = item.get("type")
        if 0 <= i < len(photos) and kind in PHOTO_TYPES:
            shade = item.get("this_shade")
            classified.setdefault(i, {"url": small_jpg(photos[i], 1200), "type": kind,
                                      "this_shade": shade if isinstance(shade, bool) else None})
    return [classified[i] for i in sorted(classified)]


def small_jpg(url: str, size: int) -> str:
    """dm image link as a JPEG of at most size x size (Threads takes JPEG/PNG, not the WebP/AVIF of f_auto)."""
    return re.sub(r"f_auto,q_auto,c_fit,h_\d+,w_\d+", f"f_jpg,q_auto,c_fit,h_{size},w_{size}", url)
