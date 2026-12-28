"""Optional single consumer of my_chat_member. Never remove a webhook or start a second publisher."""
import asyncio
import os

from aiogram import Bot
from aiogram.exceptions import TelegramConflictError, TelegramUnauthorizedError
from aiogram.types import ChatMemberAdministrator, ChatMemberOwner

import core
import spaces
from services import channels


def bot_id():
    token = os.getenv("TG_TOKEN", "").strip()
    value, separator, _ = token.partition(":")
    return value if separator and value.isdecimal() else ""


def status():
    row = spaces.root().db.execute("SELECT value FROM settings WHERE key='tg_discovery'").fetchone()
    return row[0] if row else ""


def configure(value):
    db = spaces.root().db
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('tg_discovery',?)", (value,))
    db.commit()


def record(update):
    event = update.my_chat_member
    if not event or event.chat.type not in ("group", "supergroup", "channel"):
        return
    member = event.new_chat_member
    if member.status in ("left", "kicked"):
        access = "left"
    elif isinstance(member, ChatMemberOwner):
        access = "admin"
    elif isinstance(member, ChatMemberAdministrator):
        access = "admin" if event.chat.type != "channel" or member.can_post_messages else "blocked"
    else:
        access = "member"
    channels.remember("tg", event.chat.id, event.chat.title, access)


class Discovery:
    name = "Telegram · список групп"

    async def listen(self, bot, identity):
        if (await bot.get_webhook_info()).url:
            if status() == identity:
                configure("webhook")
            return
        offset = None
        while status() == identity:
            batch = await bot.get_updates(offset=offset, timeout=20, allowed_updates=["my_chat_member"])
            if status() != identity:
                return
            for event in batch:
                record(event)
                offset = event.update_id + 1
            if not batch:
                await asyncio.sleep(1)

    async def run(self):
        while True:
            identity = bot_id()
            if identity and status() == identity:
                try:
                    async with Bot(os.environ["TG_TOKEN"].strip()) as bot:
                        await self.listen(bot, identity)
                except (TelegramConflictError, TelegramUnauthorizedError, ValueError):
                    if status() == identity:
                        configure("conflict")
                except Exception as exc:
                    core.log.warning("Поиск групп Telegram временно недоступен (%s)", type(exc).__name__)
                    await asyncio.sleep(30)
            await asyncio.sleep(5)
