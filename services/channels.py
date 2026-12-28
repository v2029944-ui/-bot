"""Known destinations belong to the bot. Only live workspace settings define where posts go."""
import asyncio
import secrets
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import configuration
import core
import dialog_state
import resources
import spaces

PLATFORM = {"max": "MAX", "tg": "Telegram"}
ACCESS = {"admin": "✅ Администратор", "member": "👤 Участник", "blocked": "⛔ Нет права публикации",
          "left": "⛔ Бот удалён", "unknown": "❔ Права не подтверждены"}
MAX_EVENTS = ("bot_added", "bot_removed", "chat_title_changed")


@dataclass(frozen=True)
class Check:
    report: str
    chat_id: int | None = None
    title: str = ""
    access: str = "unknown"


def remember(platform, address, title="", access="unknown", *, only_new=False):
    if not (configuration.chat_id(str(address)) or platform == "tg" and configuration.telegram_channel(str(address))):
        return
    db = spaces.root().db
    conflict = "NOTHING" if only_new else """UPDATE SET
        title=COALESCE(NULLIF(excluded.title,''),directory_chats.title), access=excluded.access,
        revision=directory_chats.revision+1"""
    db.execute(f"""INSERT INTO directory_chats(platform,address,title,access) VALUES(?,?,?,?)
        ON CONFLICT(platform,address) DO {conflict}""",
               (platform, str(address), " ".join(str(title or "").split())[:100], access))
    db.commit()


def max_event(update):
    if not spaces.INSTALLED:
        return
    kind = update.get("update_type")
    if kind in MAX_EVENTS:
        remember("max", update.get("chat_id"), update.get("title"), "left" if kind == "bot_removed" else "unknown")
    elif kind == "message_created":
        recipient = (update.get("message") or {}).get("recipient") or {}
        if recipient.get("chat_type") in ("chat", "channel"):
            remember("max", recipient.get("chat_id"), only_new=True)


def live():
    rows = [list(row) for row in spaces.root().db.execute(
        "SELECT id,name,max_channel,tg_channel FROM workspaces WHERE state='ready' ORDER BY id")]
    if not spaces.management_only():
        row = spaces.settings_record(0)
        rows.insert(0, [0, row["name"], row["max_channel"], row["tg_channel"]])
    return rows


def destinations(values):
    return [(platform, address) for platform, field in zip(PLATFORM, values[-2:])
            for address in (field or "").split(",") if address]


def bindings(rows):
    result = defaultdict(list)
    for row in rows:
        for key in destinations(row):
            result[key].append(row[0])
    return result


async def inspect(adapter, keys, bound):
    limit = asyncio.Semaphore(4)

    async def one(key):
        platform, address = key
        try:
            async with limit:
                if platform == "max":
                    return await adapter.check_channel(address)
                return await spaces.check_telegram_channel(bound.get(key, [0])[0], address)
        except Exception as exc:
            core.log.warning("Сбой проверки %s (%s)", platform, type(exc).__name__)
            return Check(f"{PLATFORM[platform]}: не удалось проверить канал (ID {address}).")

    keys = list(dict.fromkeys(keys))
    def revision(key):
        row = spaces.root().db.execute("SELECT revision FROM directory_chats WHERE platform=? AND address=?", key).fetchone()
        return row[0] if row else None

    versions = {key: revision(key) for key in keys}
    results = dict(zip(keys, await asyncio.gather(*(one(key) for key in keys))))
    for key, check in results.items():
        platform, address = key
        if versions[key] != revision(key):
            results[key] = Check(f"{PLATFORM[platform]} · {address} — права изменились. Проверьте ещё раз.")
            continue
        remember(platform, address, check.title, check.access)
    return results


def report_pages(rows, checked):
    same = defaultdict(set)
    for key, teams in bindings(rows).items():
        same[key[0], str(checked[key].chat_id or key[1])].update(teams)
    pages: list[str] = []
    for row in rows:
        sid, name, _, telegram = row
        heading = f"Пространство №{sid} · {' '.join(name.split())[:80]}"
        if sid == 0 and not spaces.configured_root(spaces.root().db):
            heading += " (из .env)"
        section = ""
        for platform, address in destinations(row):
            check = checked[platform, address]
            icon = ACCESS[check.access].split()[0]
            block = f"{icon} {check.report}"
            others = sorted(same[platform, str(check.chat_id or address)] - {sid})
            if others:
                block += "\nЭта группа " + PLATFORM[platform] + " также подключена в пространстве " + (
                    ", ".join(f"№{other}" for other in others)[:300] + ".")
            if not section:
                section = heading
            if len(f"{section}\n\n{block}".encode("utf-16-le")) > 7400:
                pages.append(section)
                section = heading + " (продолжение)"
            section += "\n\n" + block
        if not telegram:
            section += "\nTelegram: не подключён."
        joined = f"{pages[-1]}\n\n{section}" if pages else section
        if pages and len(joined.encode("utf-16-le")) <= 7600:
            pages[-1] = joined
        else:
            pages.append(section)
    return pages


async def report(adapter, uid, parts):
    if not spaces.INSTALLED or not core.is_global_admin(adapter, uid):
        return "⛔ Все каналы проверяет главный администратор в разделе «Обслуживание».", None
    controls = [[("🔄 Проверить каналы", "m:channels")], [("← Обслуживание", "m:service")]]
    state = dialog_state.PendingMap(spaces.root().db, "channel_report")
    key = ("max", str(uid))
    saved: dict[str, Any] | None
    if len(parts) == 2:
        async with resources.slot("channel_check", 1):
            state.pop(key, None)
            rows = live()
            if not rows:
                return "Нет рабочих пространств с каналами для проверки.", controls
            bound = bindings(rows)
            checked = await inspect(adapter, bound, bound)
            if rows != live() or not core.is_global_admin(adapter, uid):
                return "Состав пространств или каналы изменились во время проверки. Запустите её ещё раз.", controls
            saved = {"token": secrets.token_urlsafe(8), "snapshot": rows, "pages": report_pages(rows, checked)}
            state[key] = saved
        page = 0
    else:
        saved = state.get(key)
        if (len(parts) != 4 or not saved or parts[2] != saved["token"] or saved.get("snapshot") != live()
                or not parts[3].isascii() or not parts[3].isdecimal() or len(parts[3]) > 8):
            return "Отчёт устарел. Запустите проверку каналов ещё раз.", controls
        page = min(int(parts[3]), len(saved["pages"]) - 1)
    pages = saved["pages"]
    nav = []
    if page:
        nav.append(("← Назад", f"m:channels:{saved['token']}:{page - 1}"))
    if page + 1 < len(pages):
        nav.append(("Далее →", f"m:channels:{saved['token']}:{page + 1}"))
    text = f"Проверка каналов · пространств: {len(saved['snapshot'])}"
    if len(pages) > 1:
        text += f" · страница {page + 1} из {len(pages)}"
    return f"{text}\n№ — номер пространства, ID — адрес группы или канала.\n\n{pages[page]}", ([nav] if nav else []) + controls
