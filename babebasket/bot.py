"""The button bot: keeps a Discord gateway connection open and answers taps on review-card buttons.

Run by the LaunchAgent com.babebasket.bot (`scripts/install_bot_agent.sh`), or by hand: `python -m babebasket bot`.
It only records taps (babebasket/buttons.py); `check` still does the work every minute. If the bot is down,
a tap shows "This interaction failed" and nothing is recorded, so tap again once it is back.

discord.py is used only as the gateway transport: the answer to each tap is built by `buttons.handle` and sent
as a raw interaction callback, so all the card logic stays testable without a connection.
"""

from __future__ import annotations

import asyncio
import sys

import discord as dpy  # the discord.py package (not babebasket.discord)

from babebasket import buttons, config, db
from babebasket.discord import API, BOT_UA
from babebasket.http import request_json

HANDLED = (dpy.InteractionType.component, dpy.InteractionType.modal_submit)


def answer(interaction_id: str, token: str, body: dict) -> None:
    request_json(f"{API}/interactions/{interaction_id}/{token}/callback", method="POST",
                 headers={"User-Agent": BOT_UA}, body=body, retries=0, timeout=2.5)


def tap(cfg: dict, raw: dict) -> dict:
    conn = db.connect()
    try:
        wish_thread = str(cfg.get("discord", {}).get("wish_thread_id") or "") or None
        return buttons.handle(conn, raw, cfg["discord"].get("owner_user_ids", []), wish_thread_id=wish_thread)
    finally:
        conn.close()


class Bot(dpy.Client):
    def __init__(self, cfg: dict):
        super().__init__(intents=dpy.Intents.none())  # taps arrive without any intent
        self.cfg = cfg

    async def on_ready(self) -> None:
        print(f"button bot online as {self.user}", flush=True)

    async def on_interaction(self, interaction: dpy.Interaction) -> None:
        if interaction.type not in HANDLED:
            return
        custom_id = str((interaction.data or {}).get("custom_id", ""))
        if not custom_id.startswith(buttons.PREFIX + "|"):
            return
        raw = {"type": interaction.type.value, "data": interaction.data, "user_id": str(interaction.user.id),
               "message_id": str(interaction.message.id) if interaction.message else None}
        try:
            body = await asyncio.to_thread(tap, self.cfg, raw)
        except Exception as err:  # never leave a tap unanswered without saying why
            print(f"! tap {custom_id}: {err}", file=sys.stderr, flush=True)
            body = {"type": 4, "data": {"content": f"⚠️ Lỗi: {str(err)[:150]}", "flags": 64}}
        try:
            await asyncio.to_thread(answer, str(interaction.id), interaction.token, body)
        except Exception as err:
            print(f"! answer {custom_id}: {err}", file=sys.stderr, flush=True)
            return
        print(f"tap {custom_id} by {interaction.user.id}", flush=True)


def run() -> None:
    cfg = config.load()
    Bot(cfg).run(config.secret("DISCORD_BOT_TOKEN"), log_handler=None)
