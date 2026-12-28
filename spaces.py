"""Изолированные рабочие пространства одного бота. Основная база остаётся пространством 0."""
import asyncio
import contextvars
import json
import sqlite3
import time
from collections import Counter
from collections.abc import MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import configuration
import dialog_state
import schema

if TYPE_CHECKING:
    from core import Adapter


@dataclass
class Root:
    db: schema.Connection
    folder: Path
    adapters: MutableMapping[str, "Adapter"]
    memories: dict[str, Any]
    name: str = "Основное"
    owner: str | None = None


def root() -> Root:
    if ROOT is None:
        raise RuntimeError("Рабочие пространства ещё не инициализированы")
    return ROOT


CURRENT: contextvars.ContextVar[Any] = contextvars.ContextVar("workspace", default=None)
INSTALLED = False
ROOT: Root | None = None
OPEN: dict[int, Any] = {}
ACTIVE: Counter[int] = Counter()
WAITING_CREATE: set[str] = set()
WAITING_MEMBER: set[tuple[int, str]] = set()
_MENU_INPUTS = ("WAITING", "WAITING_EDIT", "WAITING_REJECT", "WAITING_MEDIA", "footer_waiting")


class Mapping(MutableMapping):
    def __init__(self, name, root):
        self.name, self.root = name, root

    def value(self):
        space = CURRENT.get()
        return space.memory[self.name] if space else self.root

    def __getitem__(self, key): return self.value()[key]
    def __setitem__(self, key, value): self.value()[key] = value
    def __delitem__(self, key): del self.value()[key]
    def __iter__(self): return iter(self.value())
    def __len__(self): return len(self.value())


class Set:
    def __init__(self, root): self.root = root
    def value(self): return CURRENT.get().waiting_rule if CURRENT.get() else self.root
    def __contains__(self, key): return key in self.value()
    def __len__(self): return len(self.value())
    def __iter__(self): return iter(self.value())
    def __getattr__(self, name): return getattr(self.value(), name)


class Database:
    def __getattr__(self, name):
        return getattr(CURRENT.get().db if CURRENT.get() else root().db, name)


class Folder:
    def __init__(self, child=""): self.child = child
    def value(self):
        base = CURRENT.get().folder if CURRENT.get() else root().folder
        return base / self.child if self.child else base
    def __truediv__(self, other): return self.value() / other
    def __fspath__(self): return str(self.value())
    def __str__(self): return str(self.value())
    def __getattr__(self, name): return getattr(self.value(), name)


def active_id():
    return CURRENT.get().id if CURRENT.get() else 0


def review_workspace_name():
    if not INSTALLED:
        return ""
    space = CURRENT.get()
    name = space.name if space else root().name
    return " ".join(name.split())[:80]


def review_workspace_heading():
    name = review_workspace_name()
    return f"Пространство: {name} (№{active_id()})" if name else ""


def strip_review_workspace_heading(text):
    heading = review_workspace_heading()
    if not heading:
        return text
    bare = heading.rsplit(" (№", 1)[0]
    suffix = f" (№{active_id()})"
    while text:
        first, _, rest = text.partition("\n")
        first = first.strip()
        body = rest.lstrip("\r\n")
        numbered = first.startswith("Пространство: ") and first.endswith(suffix)
        if not numbered and (first != bare or body == rest):
            break
        text = body
    return text


@contextmanager
def enter(space):
    token = CURRENT.set(space)
    try:
        yield
    finally:
        CURRENT.reset(token)


@contextmanager
def handling(space):
    ACTIVE[space.id] += 1
    try:
        with enter(space):
            yield
    finally:
        ACTIVE[space.id] -= 1
        if not ACTIVE[space.id]:
            del ACTIVE[space.id]


def install():
    global INSTALLED, ROOT
    if INSTALLED:
        return

    import core
    import post_footer
    ROOT = Root(db=core.db, folder=Path(core.DATA), adapters=core.ADAPTERS, memories={})
    root().db.execute("""CREATE TABLE IF NOT EXISTS workspaces (
        id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT,owner TEXT UNIQUE,max_channel TEXT,tg_channel TEXT)""")
    schema.add_columns(root().db, "workspaces", ("state TEXT DEFAULT 'ready'", "error TEXT DEFAULT ''"))
    root().db.execute("""CREATE TABLE IF NOT EXISTS archived_workspaces (
        id INTEGER PRIMARY KEY, name TEXT, owner TEXT, max_channel TEXT, tg_channel TEXT)""")
    root().db.execute("CREATE TABLE IF NOT EXISTS workspace_routes(uid TEXT PRIMARY KEY, sid INTEGER)")
    root().db.execute("DROP INDEX IF EXISTS workspace_max_group")
    root().db.execute("DROP INDEX IF EXISTS workspace_tg_group")
    root().db.commit()
    saved = configured_root(root().db)
    root().name = saved["name"] if saved else core.env("COMPANY", "Основное")
    root().owner = saved["owner"] if saved else None
    ad = root().adapters["max"]
    if not hasattr(ad, "global_admins"):
        ad.global_admins = ad.base_admins[:]
    if saved:
        ad.base_admins = list(dict.fromkeys([*ad.global_admins, saved["owner"]]))
        ad.base_approvers, ad.base_employees = [], []
    core.db = Database()
    core.DATA, core.PHOTOS, core.VIDEOS = Folder(), Folder("photos"), Folder("videos")
    for name in ("ADAPTERS", "WAITING", "WAITING_EDIT", "WAITING_REJECT", "WAITING_MEDIA",
                 "_RL_ALERT", "_ALERT_LAST", "LLM_STATE"):
        original = getattr(core, name)
        root().memories[name] = original
        setattr(core, name, Mapping(name, original))
    root().memories["footer_waiting"] = post_footer.WAITING
    post_footer.WAITING = Mapping("footer_waiting", post_footer.WAITING)
    core.WAITING_RULE = Set(core.WAITING_RULE)
    root().adapters["max"].workspace_id = 0
    INSTALLED = True
    for row in root().db.execute("SELECT * FROM workspaces").fetchall():
        try:
            get(row["id"])
        except Exception:
            core.log.exception("не удалось открыть пространство %s; остальные команды продолжают работу", row["id"])
    core.refresh_people(root().adapters["max"])


def queue_db():
    import core
    return root().db if INSTALLED else core.db


def global_admin_ids() -> list[str]:
    if not INSTALLED:
        return []
    adapter = root().adapters["max"]
    return getattr(adapter, "global_admins", getattr(adapter, "base_admins", []))


def global_admin(uid):
    return str(uid) in global_admin_ids()


def only_global_admins():
    return INSTALLED and getattr(root().adapters["max"], "global_admin_only", False)


def _team_access(owner):
    # NULL is deliberately not an account. Only use IDs from actual configuration.
    members = [owner] if owner else []
    admins = list(dict.fromkeys([*global_admin_ids(), *members]))
    if not admins:
        raise ValueError("Для этого пространства нужно настроить MAX_ADMINS.")
    return members, admins


def management_only(db=None):
    if db is None:
        if not INSTALLED:
            return False
        db = root().db
    return db.execute("SELECT 1 FROM settings WHERE key='root_management_only' AND value='1'").fetchone() is not None


def in_management_only():
    return not active_id() and management_only()


def _get(sid):
    if not sid:
        return None
    if sid in OPEN:
        return OPEN[sid]
    row = root().db.execute("SELECT * FROM workspaces WHERE id=?", (sid,)).fetchone()
    if not row:
        raise ValueError("Пространство не найдено")
    from types import SimpleNamespace

    import core
    from max_ import Max
    from tg import Telegram
    folder = root().folder / "spaces" / str(sid)
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(folder / "drafts.db", check_same_thread=False)
    memory: dict[str, Any] = {"ADAPTERS": {}}
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA busy_timeout=5000")
        objects = root().db.execute("SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' AND tbl_name NOT IN ('workspaces','workspace_routes','archived_workspaces','common_rules') ORDER BY type DESC").fetchall()
        for obj in objects:
            if obj["type"] == "table":
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (obj["name"],)).fetchone():
                    db.execute(obj["sql"])
                existing = {c["name"] for c in db.execute(f'PRAGMA table_info("{obj["name"]}")')}
                for col in root().db.execute(f'PRAGMA table_info("{obj["name"]}")'):
                    if col["name"] not in existing:
                        default = " DEFAULT " + col["dflt_value"] if col["dflt_value"] is not None else ""
                        db.execute(f'ALTER TABLE "{obj["name"]}" ADD COLUMN "{col["name"]}" {col["type"]}{default}')
        for obj in objects:
            if obj["type"] == "index" and not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (obj["name"],)).fetchone():
                db.execute(obj["sql"])
        db.commit()
        schema.audit_tables(db)
        memory = {name: {} for name in root().memories}
        for name, original in root().memories.items():
            if isinstance(original, dialog_state.PendingMap):
                memory[name] = dialog_state.PendingMap(db, original.kind)
        memory["LLM_STATE"] = {"ok": 0., "err": 0., "msg": ""}
        space = SimpleNamespace(id=sid, name=row["name"], folder=folder, db=db, memory=memory,
                                waiting_rule=dialog_state.PendingSet(db), last_housekeeping=time.monotonic())
        memory["ADAPTERS"] = {}
        with enter(space):
            core.PHOTOS.mkdir(parents=True, exist_ok=True)
            core.VIDEOS.mkdir(parents=True, exist_ok=True)
            root_max = root().adapters["max"]
            members, admins = _team_access(row["owner"])
            ad = Max(root_max.http.headers["Authorization"], row["max_channel"], members, members, admins)
            ad.workspace_id = sid
            memory["ADAPTERS"]["max"] = ad
            import os
            if row["tg_channel"]:
                if not os.getenv("TG_TOKEN", "").strip():
                    raise ValueError("Для группы Telegram пространства нужен TG_TOKEN в .env.")
                memory["ADAPTERS"]["tg"] = Telegram(os.environ["TG_TOKEN"], row["tg_channel"])
            core.startup()
    except BaseException:
        db.close()
        for adapter in memory.get("ADAPTERS", {}).values():
            close = adapter.http.aclose if adapter.name == "max" else adapter.bot.session.close
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(close())
            else:
                task = loop.create_task(close())
                task.add_done_callback(lambda t: t.cancelled() or t.exception())
        raise
    OPEN[sid] = space
    return space


def get(sid):
    if not sid:
        return None
    if sid in OPEN:
        return OPEN[sid]
    import core
    try:
        space = _get(sid)
    except Exception as exc:
        root().db.execute("UPDATE workspaces SET state='failed',error=? WHERE id=?", (core.err(exc)[:200], sid))
        root().db.commit()
        raise
    root().db.execute("UPDATE workspaces SET state='ready',error='' WHERE id=? AND state!='ready'", (sid,))
    root().db.commit()
    return space


def _root_allows(uid):
    allowed = root().adapters["max"].allowed
    return allowed is None or str(uid) in allowed


def clear_root_workspace_input(uid):
    if INSTALLED:
        WAITING_CREATE.discard(str(uid))
        settings_state().pop(("max", str(uid)), None)


def select_for_user(uid, sid):
    db = root().db
    db.execute("INSERT OR REPLACE INTO workspace_routes VALUES(?,?)", (str(uid), sid))
    db.commit()


def select_for_draft_input(uid):
    if not INSTALLED:
        return
    uid = str(uid)
    sid = active_id()
    clear_draft_inputs(uid, keep=sid)
    select_for_user(uid, sid)


def clear_draft_inputs(uid, keep):
    key = ("max", str(uid))
    memories = {0: root().memories, **{sid: space.memory for sid, space in OPEN.items()}}
    cleared = False
    for sid, memory in memories.items():
        if sid != keep:
            for name in ("WAITING", "WAITING_EDIT", "WAITING_REJECT", "WAITING_MEDIA"):
                if memory[name].pop(key, None) is not None:
                    cleared = True
    return cleared


def clear_media_input(uid):
    import core

    key = ("max", str(uid))
    if INSTALLED:
        for memory in [root().memories, *(space.memory for space in OPEN.values())]:
            memory["WAITING_MEDIA"].pop(key, None)
    else:
        core.WAITING_MEDIA.pop(key, None)


def archived_selection(uid):
    return root().db.execute("""SELECT 1 FROM workspace_routes r
                                JOIN archived_workspaces a ON a.id=r.sid WHERE r.uid=?""", (str(uid),)).fetchone() is not None


def submission_teams(uid) -> dict[int, str]:
    """A sender can choose between teams where they have participant access."""
    uid = str(uid)
    teams: dict[int, str] = {}
    if only_global_admins():
        import core
        # Never offer the service workspace or a team the sender cannot use.
        with enter(None):
            if not management_only() and core.is_member(root().adapters["max"], uid):
                teams[0] = root().name
        for sid, space in sorted(OPEN.items()):
            if uid in space.memory["ADAPTERS"]["max"].allowed:
                teams[sid] = space.name
        return teams
    if global_admin(uid):
        return {}
    if uid in root().adapters["max"].admins:
        return teams
    if not management_only() and _root_allows(uid):
        teams[0] = root().name
    for sid, space in OPEN.items():
        adapter = space.memory["ADAPTERS"]["max"]
        if uid in adapter.admins:
            return {}
        if uid in adapter.allowed:
            teams[sid] = space.name
    return teams


def submission_workspace(uid, teams=None):
    uid = str(uid)
    if teams is None:
        teams = submission_teams(uid)
    if teams:
        saved = root().db.execute("SELECT value FROM prefs WHERE platform='max' AND uid=? AND key='submission_team'",
                                  (uid,)).fetchone()
        for sid in teams:
            if saved and str(sid) == saved["value"]:
                return sid
        if only_global_admins():
            # Do not let an admin's navigation or revoked access silently redirect a post.
            return next(iter(teams)) if not saved and len(teams) == 1 else None
    sid = for_user(uid)
    if not sid and archived_selection(uid):
        return min(teams) if teams else None
    return sid


def submission_menu(uid, page=0):
    teams = submission_teams(uid)
    if not teams:
        return "Нет доступных рабочих команд. Обратитесь к администратору.", None
    current = submission_workspace(uid, teams)
    page = min(page, (len(teams) - 1) // 10)
    rows = [[(f"{'✅ ' if sid == current else ''}{name[:42]} · №{sid}", f"w:0:m:send_team:{sid}")]
            for sid, name in list(teams.items())[page * 10:page * 10 + 10]]
    nav = []
    if page:
        nav.append(("← Назад", f"w:0:m:send_teams:{page - 1}"))
    if (page + 1) * 10 < len(teams):
        nav.append(("Далее →", f"w:0:m:send_teams:{page + 1}"))
    if nav:
        rows.append(nav)
    return "Выберите команду для следующих материалов. Сменить её можно командой /team.", rows


async def _submission_callback(adapter, cb, uid, payload):
    await adapter.answer_callback(cb, notification=None)
    _, action, number = payload.split(":", 2)
    if not (number.isascii() and number.isdigit() and len(number) <= 9):
        return
    if action == "send_teams":
        await adapter.send_notice_menu(uid, *submission_menu(uid, int(number)), global_menu=True)
        return
    # Recheck access at the time of the click. Selection grants no additional rights.
    sid = int(number)
    teams = submission_teams(uid)
    if sid not in teams:
        await adapter.notify(uid, "Эта команда больше недоступна. Проверьте список через /team.")
        return
    db = root().db
    db.execute("INSERT OR REPLACE INTO prefs(platform,uid,key,value) VALUES('max',?,'submission_team',?)",
               (uid, str(sid)))
    db.commit()
    # The next attachment must not replace media in a previously opened draft.
    clear_media_input(uid)
    await adapter.notify(uid, f"Выбрана команда «{teams[sid]}» №{sid}. Пришлите фото или видео с подписью. "
                              "Сменить команду можно через /team.")


def route_submission(message):
    sid = submission_workspace((message.get("sender") or {}).get("user_id"))
    message["_space"] = sid if sid is not None else 0
    if sid is None:
        message["_workspace_selection_required"] = True


def resolve_legacy_submission(message):
    if INSTALLED and message.pop("_team_choice_required", False):
        route_submission(message)


def _can_resume_input(uid, sid):
    """Незавершённый ввод меняет маршрут владельца только пока доступ к команде открыт."""
    key = ("max", uid)
    if sid == 0:
        if not _root_allows(uid):
            return False
        if global_admin(uid) and (uid in WAITING_CREATE or settings_state().get(key, {}).get("waiting")):
            return True
        space = root_context()
    else:
        space = OPEN.get(sid)
        if space is None or uid not in space.memory["ADAPTERS"]["max"].allowed:
            return False
    return (any(key in space.memory.get(name, {}) for name in _MENU_INPUTS)
            or key in space.waiting_rule or (sid, uid) in WAITING_MEMBER)


def _member_route(uid, selected, management):
    if selected is not None:
        if archived_selection(uid):
            return 0
        if selected == 0 and _root_allows(uid) and (not management or global_admin(uid)):
            return 0
        if selected in OPEN and uid in OPEN[selected].memory["ADAPTERS"]["max"].allowed:
            return selected
    if global_admin(uid):
        return 0
    for sid, space in OPEN.items():
        if uid in space.memory["ADAPTERS"]["max"].allowed:
            return sid
    return 0


def for_user(uid, continue_input=False):
    """Новый материал владельца идёт в свою команду, ответ на форму — в место её открытия."""
    uid = str(uid)
    management = management_only()
    db = root().db
    owner = db.execute("SELECT id FROM workspaces WHERE owner=?", (uid,)).fetchone()
    home = owner["id"] if owner else None
    if home is None and root().owner == uid and not management:
        home = 0
    if home is not None and not continue_input:
        return home

    route = db.execute("SELECT sid FROM workspace_routes WHERE uid=?", (uid,)).fetchone()
    selected = route["sid"] if route else None
    if home is None:
        return _member_route(uid, selected, management)
    if selected is not None and _can_resume_input(uid, selected):
        return selected
    return home


@contextmanager
def notification_target(adapter, uid):
    """Bind system notices to the recipient's space without changing saved routes."""
    if INSTALLED and adapter is root().adapters.get("max"):
        import core
        with enter(get(for_user(uid, continue_input=True))):
            yield core.ADAPTERS["max"]
    else:
        yield adapter


def clear_menu_input(uid):
    import core
    key = ("max", uid)
    for memory in [root().memories, *(s.memory for s in OPEN.values())]:
        for name in _MENU_INPUTS:
            memory[name].pop(key, None)
    getattr(core.WAITING_RULE, "root", core.WAITING_RULE).discard(key)
    for space in OPEN.values():
        space.waiting_rule.discard(key)
    WAITING_MEMBER.difference_update({k for k in WAITING_MEMBER if k[1] == uid})
    clear_root_workspace_input(uid)


def stamp(update):
    if not INSTALLED or update.get("update_type") != "message_created":
        return update
    message = update.get("message") or {}
    if (message.get("recipient") or {}).get("chat_type", "dialog") != "dialog":
        return update  # сообщение в группе не должно отменять личную правку или настройку
    body = message.get("body") or {}
    text = (body.get("text") or "").strip()
    uid = str((message.get("sender") or {}).get("user_id"))
    if any(a.get("type") in ("image", "video") for a in body.get("attachments") or []):
        message = dict(message)
        selected = root().db.execute("SELECT sid FROM workspace_routes WHERE uid=?", (uid,)).fetchone()
        sid = selected["sid"] if selected else 0
        memory = root().memories if not sid else OPEN[sid].memory if sid in OPEN else {}
        waiting = memory.get("WAITING_MEDIA", {}).get(("max", uid))
        if waiting:
            # Freeze the edit intent before handing off to the material worker.
            message.update(_space=sid, _media_edit=waiting)
        else:
            route_submission(message)
        return {**update, "message": message}
    if text in ("/menu", "/myspace", "/admin") and (global_admin(uid) or root().owner == uid or root().db.execute("SELECT 1 FROM workspaces WHERE owner=?", (uid,)).fetchone()):
        clear_menu_input(uid)
    continuing = bool(text) and not body.get("attachments") and (not text.startswith("/") or text == "/cancel")
    message = {**message, "_space": for_user(uid, continue_input=continuing)}
    if only_global_admins() and text.split("@", 1)[0].lower() == "/team":
        # A saved navigation route may refer to a team that has since been archived.
        message["_space"] = 0 if global_admin(uid) else next(iter(submission_teams(uid)), 0)
    elif text in ("/admin", "/menu", "/myspace") and global_admin(uid):
        message["_space"] = 0
        select_for_user(uid, 0)
    elif global_admin(uid) and text and text.split(maxsplit=1)[0].split("@")[0].lower() == "/status":
        message["_space"] = 0
    elif text == "/myspace":
        owner = root().db.execute("SELECT id FROM workspaces WHERE owner=?", (uid,)).fetchone()
        if owner:
            message["_space"] = owner["id"]
            select_for_user(uid, owner["id"])
    return {**update, "message": message}


async def route_message(adapter, message, source_key):
    if not INSTALLED or getattr(adapter, "workspace_id", None) != 0 or message.get("_routed"):
        return False
    sid = message.get("_space", for_user((message.get("sender") or {}).get("user_id")))
    if sid:
        space = get(int(sid))
        with handling(space):
            await space.memory["ADAPTERS"]["max"].on_message({**message, "_routed": True}, source_key=source_key)
        return True
    return False


def clear_review_confirmation(uid):
    if global_admin(uid):
        dialog_state.PendingMap(root().db, "review_clear").pop(("max", str(uid)), None)


def is_review_inbox(payload: str) -> bool:
    return payload == "m:pending:all" or payload.startswith("m:pending:all:")


def is_team_choice(payload):
    return payload == "m:team_select" or payload.startswith("m:team_choices:")


async def route_update(adapter, update):
    if not INSTALLED or getattr(adapter, "workspace_id", None) != 0 or update.get("_routed"):
        return False
    kind = update.get("update_type")
    if kind == "message_created":
        message = {"_space": 0, **update["message"]}  # старые команды относятся к основному пространству
        if not message["_space"]:
            await adapter.on_message({**message, "_routed": True})
            return True
        return await route_message(adapter, message, None)
    if kind == "bot_started":
        uid = update["user"]["user_id"]
        sid = 0 if global_admin(uid) else for_user(uid)
        if sid:
            return await _route_workspace_update(adapter, update, sid, str(uid))
    if kind == "message_callback":
        return await _route_callback(adapter, update)
    return False


async def _route_callback(adapter, update):
    import core
    cb = update["callback"]
    payload = cb.get("payload") or ""
    sid = 0
    if payload.startswith("w:"):
        _, number, payload = payload.split(":", 2)
        sid = int(number)
        update = {**update, "callback": {**cb, "payload": payload, "_button_payload": cb["payload"]}}
    if payload.startswith("d:source:"):
        await adapter.on_callback(update["callback"])
        return True
    uid = str(cb["user"]["user_id"])
    if only_global_admins() and sid == 0 and payload.startswith(("m:send_team:", "m:send_teams:")):
        await _submission_callback(adapter, update["callback"], uid, payload)
        return True
    if is_team_choice(payload):
        await adapter.reject_participant_callback(
            {**cb, "message": update.get("message")},
            "Материалы автоматически передаются администратору. Пришлите фото или видео с подписью.",
        )
        return True
    admin_home = payload in ("m:admin", "m:menu") and global_admin(uid)
    if admin_home:
        sid = 0
    navigate = payload.startswith("m:") and not is_review_inbox(payload) and not payload.startswith(
        ("m:space_save:", "m:space_apply:", "m:cancel"))
    if navigate:
        space = OPEN.get(sid) if sid else None
        local = space.memory["ADAPTERS"]["max"] if space else adapter
        if (not sid or space) and core.is_admin(local, uid) and clear_draft_inputs(uid, keep=sid):
            update = {**update, "callback": {**update["callback"], "_draft_input_cancelled": True}}
    if admin_home:
        clear_menu_input(uid)
    if sid:
        return await _route_workspace_update(adapter, update, sid, uid, payload)
    return await _route_root_callback(adapter, update, cb, uid, payload)


async def _route_root_callback(adapter, update, cb, uid, payload):
    import core
    home = for_user(uid)
    if home and not core.is_member(adapter, uid):
        space = get(home)
        with enter(space):
            own = space.memory["ADAPTERS"]["max"]
            if not core.is_admin(own, uid):
                await own.reject_participant_callback({**cb, "message": update.get("message")})
            elif payload in ("m:admin", "m:menu"):
                # Only navigation may cross a stale root namespace. Never reinterpret draft IDs.
                select_for_user(uid, home)
                with handling(space):
                    await own.handle({**update, "_routed": True, "callback": {**cb, "payload": "m:admin"}})
            else:
                await own.send_notice_menu(uid, "Эта кнопка относится к основному пространству. Откройте свой пост заново.",
                                           [[("Моё пространство", "m:admin")]])
        return True
    # A confirmation or cancel button belongs to its original dialog.
    # An old button must not redirect text away from the current space.
    if core.is_admin(adapter, uid) and not is_review_inbox(payload) and not payload.startswith(
            ("d:", "m:space_save:", "m:space_apply:", "m:cancel")) and (
            not archived_selection(uid) or (global_admin(uid) and payload == "m:root_workspace")):
        select_for_user(uid, 0)
    # Разворачиваем namespace основного пространства, не перенаправляя по владельцу.
    await adapter.handle({**update, "_routed": True})
    return True


async def _route_workspace_update(adapter, update, sid, uid, payload=""):
    if sid not in OPEN and not settings_record(sid):
        await adapter.notify(uid, "Это пространство недоступно. Откройте актуальное меню.")
        return True
    space = get(sid)
    local = space.memory["ADAPTERS"]["max"]
    if uid in local.allowed and not payload.startswith(("d:", "m:cancel")):
        legacy_choice = payload == "m:menu" and any(
            uid in item.memory["ADAPTERS"]["max"].admins for item in OPEN.values()
        )
        if uid in local.admins or legacy_choice:
            select_for_user(uid, sid)
    with handling(space):
        await local.handle({**update, "_routed": True})
    return True


def namespace(buttons, sid):
    if sid is None:
        return buttons
    return [[{**b, "payload": f"w:{sid}:{b['payload']}"} if b.get("type") == "callback" and not b.get("payload", "").startswith("w:") else b for b in row] for row in buttons]


def payload(button):
    value = button.get("payload", "")
    return value.split(":", 2)[2] if value.startswith("w:") else value


FIELDS = ("name", "owner", "max_channel", "tg_channel")
FIELD_LABELS = {"name": "Название", "owner": "Владелец MAX",
                "max_channel": "Группа MAX", "tg_channel": "Группа Telegram"}
FIELD_PROMPTS = {
    "name": "Пришлите новое название одной строкой (до 80 знаков).",
    "owner": "Пришлите ID нового владельца в MAX.",
    "max_channel": "Пришлите полный список ID групп MAX через запятую (до 8). Например, -101, -102.",
    "tg_channel": "Пришлите полный список ID или @username групп Telegram через запятую (до 8). Для отключения пришлите «-».",
}
INPUT_HELP = ("Отправьте строки:\nНазвание пространства\nID владельца в MAX\nID группы MAX\n"
              "ID или @username группы Telegram (или «-», если Telegram не нужен).\n"
              "Четвёртую строку можно пропустить. До 8 групп на платформу через запятую.\nПосты отправляются во все указанные группы.")


def input_help():
    if not only_global_admins():
        return INPUT_HELP
    return ("Пришлите одним сообщением, каждую строку отдельно\n"
            "1. Название пространства\n2. ID групп MAX\n3. ID или @имена групп Telegram\n\n"
            "Например\nМастерская\n-101, -102\n@workshop_news\n\n"
            "Без Telegram пропустите третью строку или поставьте «-». "
            "До 8 групп на платформу через запятую. Посты отправляются во все указанные группы.")


def _workspace_details(name, owner, maximum, telegram):
    ownership = "" if only_global_admins() or not owner else f"Владелец MAX: {owner}\n"
    return f"{name}\n{ownership}Группы MAX: {maximum}\nГруппы Telegram: {telegram or 'не подключена'}"


def configured_root(db):
    """An explicit DB override wins over bootstrap .env values, including empty Telegram."""
    row = db.execute("SELECT value FROM settings WHERE key='root_workspace'").fetchone()
    if row is None:
        return None
    value = json.loads(row[0])

    if (not isinstance(value, dict) or any(field not in value for field in FIELDS) or not isinstance(value.get("name"), str)
            or not 1 <= len(value["name"]) <= 80 or not isinstance(value.get("owner"), str)
            or not configuration.user_id(value["owner"])
            or not isinstance(value.get("max_channel"), str)
            or not _valid_list(value["max_channel"], configuration.chat_id)
            or value.get("tg_channel") is not None and (not isinstance(value["tg_channel"], str) or not _valid_list(value["tg_channel"], configuration.telegram_channel))):
        raise ValueError("Повреждены настройки основного пространства в базе; восстановите их из резервной копии.")
    return value


def settings_record(sid):
    if sid:
        return root().db.execute("SELECT * FROM workspaces WHERE id=?", (sid,)).fetchone()
    saved = configured_root(root().db)
    if saved:
        return {"id": 0, **saved}
    ad = root().adapters["max"]
    admins = getattr(ad, "global_admins", ad.base_admins)
    return {"id": 0, "name": root().name, "owner": admins[0] if admins else "",
            "max_channel": str(ad.channel), "tg_channel": str(root().adapters["tg"].channel) if "tg" in root().adapters else None}


def root_context():
    from types import SimpleNamespace

    import core
    return SimpleNamespace(id=0, db=root().db, memory=root().memories, name=root().name,
                           waiting_rule=getattr(core.WAITING_RULE, "root", core.WAITING_RULE))


def persist_root(values):
    """Import env members once; later edits must not restore users removed in the menu."""
    ad = root().adapters["max"]
    if configured_root(root().db) is None:
        for uid in dict.fromkeys([*ad.base_approvers, *ad.base_employees]):
            root().db.execute("INSERT OR IGNORE INTO people(platform,uid,name,role,created) VALUES('max',?,?, 'member',?)",
                              (str(uid), str(uid), time.time()))
    root().db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('root_workspace',?)",
                      (json.dumps(dict(zip(FIELDS, values)), ensure_ascii=False),))


def settings_state():
    return dialog_state.PendingMap(root().db, "space_settings")


def _valid_list(value, valid):
    items = value.lower().split(",")
    return 1 <= len(items) <= 8 and len(set(items)) == len(items) and all(map(valid, items))


def normalize_field(field, value):
    value = value.strip()
    if field == "name" and 1 <= len(value) <= 80 and len(value.splitlines()) == 1:
        return value
    if field == "owner" and configuration.user_id(value):
        return str(int(value))
    if field == "tg_channel" and value in ("", "-"):
        return None
    if field in ("max_channel", "tg_channel"):
        items = [item.strip().lower() for item in value.split(",")]
        if len(items) != len(set(items)):
            raise ValueError("Одна группа указана дважды. Оставьте её в списке один раз.")
        valid = configuration.chat_id if field == "max_channel" else configuration.telegram_channel
        if _valid_list(",".join(items), valid):
            return ",".join(items)
    raise ValueError(FIELD_PROMPTS[field])


def _normalized_settings(parts, sid, before):
    values = [None if field == "owner" and value is None else normalize_field(field, value or "")
              for field, value in zip(FIELDS, parts)]
    validate_settings(values, sid, before)
    return values


def parse_settings(text, sid=None, before=None):
    parts = [line.strip() for line in text.strip().splitlines()]
    implicit = only_global_admins()
    required = 2 if implicit else 3
    if len(parts) not in (required, required + 1):
        raise ValueError(input_help())
    if len(parts) == required:
        parts.append("")
    if implicit:
        # Three lines from the former form (name, owner, MAX) could otherwise
        # silently set the owner's ID as MAX and the MAX group as Telegram.
        if configuration.user_id(parts[1]) and all(configuration.chat_id(s.strip()) for s in parts[2].split(",")):
            raise ValueError("ID владельца больше не нужен. Во второй строке укажите группы MAX, "
                             "в третьей — Telegram. Если ID группы MAX положительный, добавьте перед ним MAX=.")
        parts[1] = parts[1].removeprefix("MAX=").strip()
        # Retain old memberships when editing. New teams share the global admins.
        parts.insert(1, before[1] if before else None)
    return _normalized_settings(parts, sid, before)


def validate_settings(values, sid, before):
    import os

    changed = {field for index, field in enumerate(FIELDS) if before is None or values[index] != before[index]}
    _, owner, _, telegram = values
    if only_global_admins() and before is not None and "owner" in changed:
        raise ValueError("Настройки изменились. Откройте пространство заново.")
    if owner is None and not only_global_admins():
        raise ValueError("Для этого пространства нужно настроить MAX_ADMINS.")
    if "tg_channel" in changed and telegram and not os.getenv("TG_TOKEN", "").strip():
        raise ValueError("Для группы Telegram сначала подключите TG_TOKEN в .env. Без Telegram укажите «-».")
    db = root().db
    primary = configured_root(db)
    # The first save of space 0 may reuse an existing global admin from .env.
    shared_admin = only_global_admins() and global_admin(owner)
    if owner and not shared_admin and ("owner" in changed or sid == 0 and primary is None):
        if sid != 0 and primary and owner == primary["owner"]:
            raise ValueError("Этот владелец уже привязан к основному пространству. Укажите другого владельца.")
        if sid == 0 and db.execute("SELECT 1 FROM workspaces WHERE owner=? LIMIT 1", (owner,)).fetchone():
            raise ValueError("Этот владелец уже привязан к другому пространству.")


async def _resolve_telegram_channels(channel):
    """Pin Telegram aliases to IDs and reject duplicates only within this workspace."""
    import os

    from aiogram.utils.token import TokenValidationError

    from tg import Telegram

    addresses = channel.split(",")
    if not any(a.startswith("@") for a in addresses):
        return channel
    try:
        telegram = Telegram(os.getenv("TG_TOKEN", "").strip(), addresses[0])
    except TokenValidationError as exc:
        raise ValueError("Для проверки адресов Telegram задайте корректный TG_TOKEN в .env.") from exc
    try:
        ids = [await telegram.resolve_channel_id(a) if a.startswith("@") else a for a in addresses]
    finally:
        await telegram.bot.session.close()
    if len(ids) != len(set(ids)):
        raise ValueError("В списке Telegram несколько адресов одной группы. Оставьте только один.")
    return ",".join(ids)


def settings_values(row):
    return [row[field] for field in FIELDS]


def settings_card(sid):
    row = settings_record(sid)
    if not row:
        return "Пространство не найдено.", None
    buttons = [[("✏️ Изменить настройки", f"m:space_fields:{sid}")]]
    if (sid and row["state"] == "ready") or (not sid and not management_only()):
        buttons.append([("👥 Люди", f"w:{sid}:m:people"), ("⚙️ Настройки постов", f"w:{sid}:m:post_settings")])
    if sid and row["state"] == "ready":
        buttons.append([("🗃 Архивировать пространство", f"m:space_archive:{sid}")])
    buttons.append([("← Команды и люди", "m:spaces")])
    return "Пространство: " + _workspace_details(*settings_values(row)), buttons


async def check_telegram_channel(sid: int, channel: str | None) -> tuple[str, int | None]:
    import os

    from aiogram.utils.token import TokenValidationError

    from tg import Telegram

    if not channel:
        return "Telegram: не подключён.", None
    space = OPEN.get(sid)
    telegram = (space.memory["ADAPTERS"] if space else root().adapters).get("tg")
    if isinstance(telegram, Telegram):
        return await telegram.check_channel(channel)

    token = os.getenv("TG_TOKEN", "").strip()
    if not token:
        return "Telegram: для проверки нужен TG_TOKEN.", None
    try:
        telegram = Telegram(token, channel)
    except TokenValidationError:
        return "Telegram: TG_TOKEN задан в неверном формате.", None
    try:
        return await telegram.check_channel(channel)
    finally:
        await telegram.bot.session.close()


def _channel_workspaces():
    rows = [tuple(row) for row in root().db.execute(
        "SELECT id,name,max_channel,tg_channel FROM workspaces ORDER BY id")]
    if not management_only():
        row = settings_record(0)
        rows.insert(0, (0, row["name"], row["max_channel"], row["tg_channel"]))
    from itertools import zip_longest

    return [(sid, name, m, t) for sid, name, maximum, telegram in rows
            for m, t in zip_longest(maximum.split(","), telegram.split(",") if telegram else [])]


async def channels_menu(adapter, uid, parts):
    import secrets
    from collections import defaultdict

    import core
    import resources

    if not INSTALLED or not core.is_global_admin(adapter, uid):
        return "⛔ Все каналы проверяет главный администратор в разделе «Обслуживание».", None
    controls = [[("🔄 Проверить каналы", "m:channels")], [("← Обслуживание", "m:service")]]
    state = dialog_state.PendingMap(root().db, "channel_report")
    key = ("max", str(uid))
    saved: dict[str, Any] | None
    if len(parts) == 2:
        async with resources.slot("channel_check", 1):
            workspaces = _channel_workspaces()
            if not workspaces:
                state.pop(key, None)
                return "Нет рабочих пространств с каналами для проверки.", controls
            limit = asyncio.Semaphore(4)
            has_tg = {sid for sid, _, _, tg in workspaces if tg}

            async def check(sid: int, name: str, maximum: str | None, telegram: str | None):
                max_result: str | BaseException
                tg_result: tuple[str, int | None] | BaseException
                async with limit:
                    max_result, tg_result = await asyncio.gather(
                        adapter.check_channel(maximum) if maximum else asyncio.sleep(0, result=""),
                        check_telegram_channel(sid, telegram), return_exceptions=True)
                for result in (max_result, tg_result):
                    if isinstance(result, BaseException) and not isinstance(result, Exception):
                        raise result
                if isinstance(max_result, BaseException):
                    core.log.warning("Не удалось проверить канал MAX пространства %s", sid, exc_info=max_result)
                    max_result = "MAX: не удалось проверить канал."
                if isinstance(tg_result, BaseException):
                    core.log.warning("Не удалось проверить канал Telegram пространства %s", sid, exc_info=tg_result)
                    tg_result = "Telegram: не удалось проверить канал.", None
                tg_text, tg_id = tg_result
                if tg_id is None and telegram and configuration.chat_id(telegram):
                    tg_id = int(telegram)
                if telegram is None and sid in has_tg:
                    tg_text = ""
                return "\n".join(filter(None, (f"№{sid} · {' '.join(name.split())[:80]}", max_result, tg_text))), tg_id

            checked = await asyncio.gather(*(check(*workspace) for workspace in workspaces))
            if workspaces != _channel_workspaces():
                state.pop(key, None)
                return "Состав пространств или каналы изменились во время проверки. Запустите её ещё раз.", controls
            teams_by_chat: dict[int | None, list[int]] = defaultdict(list)
            for (sid, *_), (_, chat_id) in zip(workspaces, checked):
                if chat_id is not None:
                    teams_by_chat[chat_id].append(sid)
            pages: list[str] = []
            for (sid, *_), (report, chat_id) in zip(workspaces, checked):
                teams = teams_by_chat[chat_id]
                if len(teams) > 1:
                    others = ", ".join(f"№{other}" for other in teams if other != sid)
                    report += f"\nЭта группа Telegram также подключена в пространстве {others[:300]}."
                joined = f"{pages[-1]}\n\n{report}" if pages else report
                if pages and len(joined.encode("utf-16-le")) // 2 <= 3800:
                    pages[-1] = joined
                else:
                    pages.append(report)
            saved = {"token": secrets.token_urlsafe(8), "count": len({w[0] for w in workspaces}), "pages": pages}
            state[key] = saved
        page = 0
    else:
        saved = state.get(key)
        if (len(parts) != 4 or not saved or parts[2] != saved["token"]
                or not parts[3].isascii() or not parts[3].isdecimal() or len(parts[3]) > 8):
            return "Отчёт устарел. Запустите проверку каналов ещё раз.", controls
        page = min(int(parts[3]), len(saved["pages"]) - 1)

    pages = saved["pages"]
    nav = []
    if page:
        nav.append(("← Назад", f"m:channels:{saved['token']}:{page - 1}"))
    if page + 1 < len(pages):
        nav.append(("Далее →", f"m:channels:{saved['token']}:{page + 1}"))
    text = f"Проверка каналов · пространств: {saved['count']}"
    if len(pages) > 1:
        text += f" · страница {page + 1} из {len(pages)}"
    return f"{text}\n\n{pages[page]}", ([nav] if nav else []) + controls


def update_in_progress():
    try:
        return json.loads((root().folder / "update_state.json").read_text()).get("status") == "probation"
    except (OSError, ValueError, AttributeError):
        return False


async def settings_input(adapter, uid, text):
    import secrets

    import core
    if active_id() or adapter.name != "max":
        return False
    key = (adapter.name, str(uid))
    saved = settings_state().get(key)
    if not saved or not saved.get("waiting"):
        return False
    if not global_admin(uid):
        settings_state().pop(key, None)
        return False
    if text.strip() in ("/cancel", "/menu", "/admin"):
        settings_state().pop(key, None)
        await adapter.send_menu(uid, *settings_card(saved["sid"]))
        return True
    field = saved.get("field")
    if field == "owner" and only_global_admins():
        settings_state().pop(key, None)
        await adapter.send_menu(uid, *settings_card(saved["sid"]))
        return True
    try:
        if field:
            values = saved["before"][:]
            values[FIELDS.index(field)] = normalize_field(field, text)
            validate_settings(values, saved["sid"], saved["before"])
        else:
            values = parse_settings(text, saved["sid"], saved["before"])
    except ValueError as exc:
        await adapter.notify(uid, core.err(exc))
        return True
    payload = f"m:space_save:{saved['sid']}:{secrets.token_urlsafe(12)}"
    settings_state()[key] = {**saved, "waiting": False, "values": values, "payload": payload}
    name, owner, maximum, telegram = values
    if field:
        index = FIELDS.index(field)
        old, new = saved["before"][index], values[index]
        text = f"{FIELD_LABELS[field]} в пространстве №{saved['sid']}\nБыло: {old or '—'}\nСтанет: {new or '—'}"
    else:
        text = "Сохранить настройки?\nНазвание: " + _workspace_details(name, owner, maximum, telegram)
    if owner != saved["before"][1]:
        text += ("\n\nПри смене владельца прежний владелец потеряет доступ к пространству. "
                 "Остальные участники и главные администраторы сохранят свои права.")
    await adapter.send_menu(uid, text, [[("✅ Сохранить", payload)], [("Отмена", f"m:space:{saved['sid']}")]])
    return True


def settings_busy(space):
    queue = root().db
    if queue.execute("SELECT 1 FROM max_inbox WHERE space_id=? AND state IN ('pending','processing') LIMIT 1",
                     (space.id,)).fetchone():
        return True
    if queue.execute("""SELECT 1 FROM max_actions
                        WHERE state IN ('handoff','handoff_processing') AND space_id=? LIMIT 1""",
                     (space.id,)).fetchone():
        return True
    # Before routing is frozen the final workspace depends on preceding callbacks in
    # the same per-user queue. It is unsafe to attribute such a material to one space,
    # so configuration changes wait until that short ordered phase completes.
    for row in queue.execute("""SELECT payload FROM max_actions
                                WHERE state IN ('pending','processing')"""):
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if payload.get("_material_to_inbox"):
            return True
    return bool(space.db.execute("SELECT 1 FROM drafts WHERE status IN ('publishing','regenerating') OR "
                                 "(status='pending' AND COALESCE(published_to,'')!='') LIMIT 1").fetchone())


def _settings_conflict(sid, before) -> str | None:
    row = settings_record(sid)
    if not row or settings_values(row) != before:
        return "Настройки уже изменились. Откройте пространство заново."
    if update_in_progress():
        return "Обновление ещё проверяется. Повторите изменение через пару минут."
    return None


async def settings_save(adapter, uid, payload):
    import core
    key = (adapter.name, str(uid))
    state = settings_state()
    saved = state.get(key)
    if not saved or saved.get("payload") != payload:
        return "Подтверждение устарело. Откройте настройки пространства заново.", None
    state.pop(key)  # consume before any network operation
    sid, values = saved["sid"], saved["values"][:]
    before = saved["before"]
    if conflict := _settings_conflict(sid, before):
        return conflict, None
    if values[3] and values[3] != (before[3] or "").lower():
        try:
            values[3] = await _resolve_telegram_channels(values[3])
        except ValueError as exc:
            return core.err(exc), None
        if conflict := _settings_conflict(sid, before):
            return conflict, None
    space = get(sid) if sid else root_context()
    # Validate again: another workspace or the root settings may have changed since the prompt.
    try:
        validate_settings(values, sid, before)
    except ValueError as exc:
        return core.err(exc), None
    name_only = values[0] != before[0] and values[1:] == before[1:]
    if name_only and (sid or configured_root(root().db)):
        _rename_workspace(space, values)
    elif (not sid or values != before) and settings_busy(space):
        return ("Есть обработка или незавершённая публикация. Дождитесь обработки, проверьте частичные "
                "и неизвестные результаты в каналах и повторите изменение.", None)
    else:
        conflict = await _change_workspace_bindings(space, before[1], values)
        if conflict:
            return conflict, None
    text, rows = settings_card(sid)
    return "Настройки сохранены.\n\n" + text, rows


def _rename_workspace(space, values):
    db = root().db
    try:
        if space.id:
            db.execute("UPDATE workspaces SET name=? WHERE id=?", (values[0], space.id))
        else:
            persist_root(values)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    if not space.id:
        root().name = values[0]
    space.name = values[0]


async def _change_workspace_bindings(space, old_owner, values) -> str | None:
    import os

    from tg import Telegram

    old_tg = space.memory["ADAPTERS"].get("tg")
    new_tg = old_tg
    if values[3] and old_tg is None:
        new_tg = Telegram(os.environ["TG_TOKEN"], values[3])
    try:
        if space.id:
            root().db.execute("UPDATE workspaces SET name=?,owner=?,max_channel=?,tg_channel=? WHERE id=?", (*values, space.id))
        else:
            persist_root(values)
        if old_owner != values[1]:
            space.db.execute("DELETE FROM people WHERE platform='max' AND uid=?", (old_owner,))
            if space.id:
                space.db.commit()
            root().db.execute("DELETE FROM workspace_routes WHERE uid IN (?,?)", (old_owner, values[1]))
        root().db.commit()
    except BaseException as exc:
        root().db.rollback()
        if space.id:
            space.db.rollback()
        if new_tg is not None and new_tg is not old_tg:
            await new_tg.bot.session.close()
        if isinstance(exc, sqlite3.IntegrityError):
            return "Владелец уже привязан к другому пространству."
        raise

    _apply_workspace_bindings(space, old_owner, values, new_tg)
    if old_tg is not None and not values[3]:
        await old_tg.bot.session.close()
    return None


def _apply_workspace_bindings(space, old_owner, values, new_tg):
    import core
    space.name = values[0]
    ad = space.memory["ADAPTERS"]["max"]
    ad.channel = values[2]
    if space.id:
        members, ad.base_admins = _team_access(values[1])
        ad.base_approvers, ad.base_employees = members, members[:]
    else:
        root().name, root().owner = values[:2]
        ad.base_admins = list(dict.fromkeys([*ad.global_admins, values[1]]))
        ad.base_approvers, ad.base_employees = [], []
    if values[3]:
        new_tg.channel = values[3]
        space.memory["ADAPTERS"]["tg"] = new_tg
    else:
        space.memory["ADAPTERS"].pop("tg", None)
    with enter(space if space.id else None):
        core.refresh_people(ad)
        for kind in ("max_confirmation", "confirmation_channels", "people_confirmation"):
            dialog_state.PendingMap(space.db, kind).clear()
        if old_owner != values[1]:
            for kind in ("WAITING", "WAITING_EDIT", "WAITING_REJECT", "WAITING_MEDIA", "footer_waiting"):
                space.memory[kind].pop(("max", old_owner), None)
            space.waiting_rule.discard(("max", old_owner))
    core.refresh_people(root().adapters["max"])


async def settings_menu(adapter, uid, payload, parts):
    import core
    if active_id() or adapter.name != "max" or not global_admin(uid):
        return "⛔ Настройки пространств меняет только главный администратор в основном пространстве.", None
    if parts[1] == "space_save":
        return await settings_save(adapter, uid, payload)
    if len(parts) not in (3, 4) or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2]) > 9:
        return "Пространство не найдено.", None
    sid = int(parts[2])
    if not sid and management_only():
        return "Настройки публикации №0 скрыты в служебном режиме.", None
    if parts[1] == "space":
        return settings_card(sid)
    row = settings_record(sid)
    if not row:
        return "Пространство не найдено.", None
    if parts[1] == "space_fields":
        rows = [[(label, f"m:space_edit:{sid}:{field}")] for field, label in FIELD_LABELS.items()
                if field != "owner" or not only_global_admins()]
        return f"Что изменить в «{row['name']}»?", rows + [[("← К пространству", f"m:space:{sid}")]]
    field = parts[3] if len(parts) == 4 else None
    if field is not None and (field not in FIELDS or field == "owner" and only_global_admins()):
        return "Настройка не найдена.", None
    select_for_user(uid, 0)
    settings_state()[(adapter.name, str(uid))] = {
        "sid": sid, "before": settings_values(row), "waiting": True, "field": field,
    }
    text, _ = settings_card(sid)
    prompt = FIELD_PROMPTS[field] if field else input_help()
    return text + "\n\n" + prompt, core.input_rows(adapter, uid)


async def lifecycle_menu(adapter, uid, payload, parts):
    import secrets

    if active_id() or adapter.name != "max" or not global_admin(uid):
        return "⛔ Архивом управляет главный администратор.", None
    action = parts[1]
    key = ("max", str(uid))
    state = settings_state()
    if action == "space_apply":
        saved = state.get(key, {})
        if "archive" not in saved or saved.get("payload") != payload:
            return "Подтверждение устарело. Откройте пространство заново.", None
        state.pop(key)
        return await apply_lifecycle(saved)
    if action == "spaces_archive":
        page = int(parts[2]) if len(parts) == 3 and parts[2].isdigit() and len(parts[2]) < 8 else 0
        return view(page, archived=True)
    if len(parts) != 3 or not parts[2].isdigit() or len(parts[2]) > 9:
        return "Пространство не найдено.", None
    sid = int(parts[2])
    archive = action == "space_archive"
    row = settings_record(sid) if archive and sid else archived_record(sid)
    if not row:
        return "Пространство не найдено.", None
    payload = f"m:space_apply:{secrets.token_urlsafe(12)}"
    state[key] = {"sid": sid, "archive": archive, "before": settings_values(row), "payload": payload}
    if archive:
        return (f"Архивировать «{row['name']}»? Пространство перестанет принимать материалы. "
                "Его настройки, база и файлы сохранятся.",
                [[("Архивировать", payload), ("Отмена", f"m:space:{sid}")]])
    return (f"Вернуть «{row['name']}» в рабочие пространства?",
            [[("Восстановить", payload), ("Отмена", "m:spaces_archive")]])


def archived_record(sid):
    return root().db.execute("SELECT * FROM archived_workspaces WHERE id=?", (sid,)).fetchone()


def clear_workspace_confirmations(sid):
    state = settings_state()
    for key, saved in list(state.items()):
        if saved.get("sid") == sid:
            state.pop(key, None)


async def apply_lifecycle(saved):
    import core

    sid, archive = saved["sid"], saved["archive"]
    row = settings_record(sid) if archive else archived_record(sid)
    if not sid or not row or settings_values(row) != saved["before"]:
        return "Пространство уже изменилось. Откройте его заново.", None
    if update_in_progress():
        return "Обновление ещё проверяется. Повторите действие через пару минут.", None
    db = root().db
    if archive:
        space = OPEN.get(sid)
        if space is None:
            return "Откройте пространство после восстановления его работы, затем повторите архивацию.", None
        unfinished = space.db.execute("SELECT 1 FROM drafts WHERE status='pending' LIMIT 1").fetchone()
        failed = db.execute("SELECT 1 FROM max_inbox WHERE space_id=? AND state='failed' LIMIT 1", (sid,)).fetchone()
        notices = db.execute("SELECT 1 FROM max_handoff_notices WHERE space_id=? AND state IN ('pending','sending') LIMIT 1",
                             (sid,)).fetchone()
        if ACTIVE[sid] or settings_busy(space) or unfinished or failed or notices:
            return "Завершите обработку материалов и разберите черновики на проверке перед архивацией.", None
        review_cards = space.db.execute("""SELECT 1 FROM max_draft_ui u JOIN drafts d ON d.id=u.did
                                           WHERE d.status IN ('published','deleted','expired') LIMIT 1""").fetchone()
        if review_cards:
            return ("Бот ещё убирает закрытые карточки из чата. Повторите архивацию после очистки.",
                    [[("← К пространству", f"m:space:{sid}")]])
        try:
            affected = [uid for uid in space.memory["ADAPTERS"]["max"].allowed if for_user(uid) == sid]
            db.executemany("INSERT OR REPLACE INTO workspace_routes(uid,sid) VALUES(?,?)",
                           [(uid, sid) for uid in affected])
            db.execute("INSERT INTO archived_workspaces VALUES(?,?,?,?,?)", (sid, *settings_values(row)))
            db.execute("DELETE FROM workspaces WHERE id=?", (sid,))
            db.commit()
        except BaseException:
            db.rollback()
            raise
        OPEN.pop(sid)
        clear_workspace_confirmations(sid)
        WAITING_MEMBER.difference_update({key for key in WAITING_MEMBER if key[0] == sid})
        await close_space(space)
    else:
        try:
            values = _normalized_settings(settings_values(row), sid, None)
            if values[3]:
                values[3] = await _resolve_telegram_channels(values[3])
                current = archived_record(sid)
                if not current or settings_values(current) != saved["before"]:
                    return "Пространство уже изменилось. Откройте его заново.", None
                if update_in_progress():
                    return "Обновление ещё проверяется. Повторите действие через пару минут.", None
                validate_settings(values, sid, None)
        except ValueError as exc:
            return core.err(exc), None
        try:
            db.execute("INSERT INTO workspaces(id,name,owner,max_channel,tg_channel,state) VALUES(?,?,?,?,?,'provisioning')",
                       (sid, *values))
            db.execute("DELETE FROM archived_workspaces WHERE id=?", (sid,))
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            return "Владелец уже привязан к рабочему пространству.", None
        except BaseException:
            db.rollback()
            raise
        clear_workspace_confirmations(sid)
        try:
            get(sid)
        except Exception:
            return "Пространство возвращено в список. Бот повторит попытку его запуска.", view()[1]
        return settings_card(sid)
    text, rows = view()
    return "Пространство перемещено в архив.\n\n" + text, rows


def view(page=0, archived=False):
    table = "archived_workspaces" if archived else "workspaces"
    total = root().db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    page = min(max(0, page), max(0, (total - 1) // 12))
    rows = root().db.execute(f"SELECT * FROM {table} ORDER BY id LIMIT 12 OFFSET ?", (page * 12,)).fetchall()
    if archived:
        lines, buttons = ["Архив пространств"], []
        for row in rows:
            buttons.append([(f"↩️ {row['name'][:40]} · №{row['id']}", f"m:space_restore:{row['id']}")])
        if not rows:
            lines.append("Архив пуст.")
    else:
        lines, buttons = workspace_rows(rows)
    action = "m:spaces_archive" if archived else "m:spaces"
    nav = []
    if page:
        nav.append(("← Назад", f"{action}:{page - 1}"))
    if (page + 1) * 12 < total:
        nav.append(("Далее →", f"{action}:{page + 1}"))
    if nav:
        buttons.append(nav)
    if archived:
        buttons.append([("← Команды и люди", "m:spaces")])
    else:
        buttons.append([("👤 Без пространства", "m:unassigned")])
        buttons.extend([[("➕ Создать пространство", "m:space_add")], [("🗃 Архив пространств", "m:spaces_archive")]])
    return "\n".join(lines), buttons


def workspace_rows(rows):
    buttons = []
    for row in rows:
        label = row["name"][:40]
        if row["state"] != "ready":
            label += " · требует настройки"
        buttons.append([(f"⚙ {label}", f"m:space:{row['id']}")])
    if not management_only():
        primary = settings_record(0)
        buttons.append([(f"⚙ {primary['name'][:40]}", "m:space:0")])
    return ["Команды и люди" if buttons else "Команды ещё не созданы."], buttons


async def create_input(adapter, uid, text):
    import core
    if active_id() or adapter.name != "max" or str(uid) not in WAITING_CREATE:
        return False
    if not global_admin(uid):
        WAITING_CREATE.discard(str(uid))
        return False
    if text.strip() in ("/cancel", "/admin", "/menu"):
        WAITING_CREATE.discard(str(uid))
        await adapter.send_menu(uid, *view())
        return True
    try:
        parts = parse_settings(text)
    except ValueError as exc:
        await adapter.notify(uid, core.err(exc))
        return True
    if update_in_progress():
        await adapter.notify(uid, "Обновление ещё проверяется. Повторите создание пространства через пару минут.")
        return True
    if parts[3]:
        try:
            parts[3] = await _resolve_telegram_channels(parts[3])
            validate_settings(parts, None, None)
        except ValueError as exc:
            await adapter.notify(uid, core.err(exc))
            return True
        if update_in_progress():
            await adapter.notify(uid, "Обновление ещё проверяется. Повторите создание пространства через пару минут.")
            return True
    if str(uid) not in WAITING_CREATE or not global_admin(uid):
        return True
    if parts[1] is None:
        # SQLite permits multiple NULLs in the existing UNIQUE(owner) column.
        # An exact replay must reopen the same failed setup, not allocate a new DB.
        existing = root().db.execute(
            "SELECT * FROM workspaces WHERE owner IS NULL AND name=? AND max_channel=? AND tg_channel IS ?",
            (parts[0], parts[2], parts[3])).fetchone()
        if existing and existing["state"] != "failed":
            await adapter.notify(uid, "Пространство с таким названием и группами уже есть. Укажите другое название.")
            return True
    else:
        existing = root().db.execute("SELECT * FROM workspaces WHERE owner=?", (parts[1],)).fetchone()
    if existing and existing["state"] == "failed" and settings_values(existing) == parts:
        sid = existing["id"]
    else:
        try:
            cur = root().db.execute("INSERT INTO workspaces(name,owner,max_channel,tg_channel,state) VALUES(?,?,?,?,'provisioning')", parts)
            root().db.commit()
            sid = cur.lastrowid
        except sqlite3.IntegrityError:
            root().db.rollback()
            await adapter.notify(uid, "Владелец уже привязан к пространству.")
            return True
    try:
        space = get(sid)
    except Exception as exc:
        root().db.execute("UPDATE workspaces SET state='failed',error=? WHERE id=?", (core.err(exc)[:200], sid))
        root().db.commit()
        await adapter.notify(uid, "Не удалось подготовить пространство. После устранения ошибки отправьте те же строки ещё раз.")
        return True
    WAITING_CREATE.discard(str(uid))
    core.refresh_people(root().adapters["max"])
    if parts[1] is None:
        text, rows = settings_card(sid)
        rows.append([("➕ Создать ещё одно пространство", "m:space_add")])
        await adapter.send_menu(uid, "Пространство создано. Добавьте участников через «Люди». "
                                "Проверьте права бота в группах.\n\n" + text, rows)
        return True
    await adapter.send_menu(uid, "Пространство создано. Бот должен иметь право публикации в каждой указанной группе.\n" + view()[0], view()[1])
    try:
        with enter(space):
            owner_adapter = space.memory["ADAPTERS"]["max"]
            rows = [[("Открыть меню", "m:menu")]] if core.is_admin(owner_adapter, parts[1]) else None
            await owner_adapter.send_menu(parts[1], f"Для вас создано пространство «{parts[0]}». Отправьте фото с подписью. Пространство выбирается автоматически.", rows)
    except Exception:
        await adapter.notify(uid, "Пространство создано, но приветствие не доставлено. Владелец должен открыть чат с ботом в MAX.")
    return True


async def member_input(adapter, uid, text):
    key = (active_id(), str(uid))
    if key not in WAITING_MEMBER:
        return False
    import core
    if not core.is_admin(adapter, uid):
        WAITING_MEMBER.discard(key)
        return False
    if text.strip() in ("/cancel", "/menu", "/myspace"):
        WAITING_MEMBER.discard(key)
        await adapter.send_menu(uid, "Добавление отменено.", core.menu_for(adapter, uid))
        return True
    parts = [line.strip() for line in text.strip().splitlines()]
    roles = {"участник", "сотрудник", "проверяющий"}
    if len(parts) not in (1, 2) or not configuration.user_id(parts[0]) or (len(parts) == 2 and parts[1].lower() not in roles):
        await adapter.notify(uid, "Отправьте ID человека в MAX. Он будет добавлен как участник.")
        return True
    if core.role_of(adapter, parts[0]) is not None:
        await adapter.notify(uid, "Этот человек уже добавлен. Изменить его роль можно в разделе «Люди».")
        return True
    core._add_person(adapter, parts[0], parts[0], "member")
    WAITING_MEMBER.discard(key)
    await adapter.send_menu(uid, "Человек добавлен в это пространство.", core.menu_for(adapter, uid))
    try:
        name = CURRENT.get().name if CURRENT.get() else root().name if INSTALLED else "Основное"
        if only_global_admins() and len(submission_teams(parts[0])) > 1:
            prompt, rows = submission_menu(parts[0])
            await adapter.send_menu(parts[0], f"Вы добавлены в пространство «{name}». {prompt}", rows)
        else:
            await adapter.send_menu(parts[0], f"Вы добавлены в пространство «{name}». Отправьте материал с подписью.", None)
    except Exception:
        await adapter.notify(uid, "Приветствие не доставлено. Попросите человека открыть чат с ботом.")
    return True


class Maintenance:
    name = "spaces"

    async def run(self):
        import core
        import ops
        while True:
            for row in root().db.execute("SELECT id FROM workspaces WHERE state!='ready'").fetchall():
                try:
                    get(row["id"])
                except Exception:
                    core.log.warning("пространство %s пока недоступно", row["id"], exc_info=True)
            for space in list(OPEN.values()):
                if space.id not in OPEN:
                    continue
                with handling(space):
                    try:
                        await ops.flush_deferred()
                        await core.remind_once()
                        await core.warn_expiring_once()
                        if time.monotonic() - space.last_housekeeping >= int(core.env("HOUSEKEEPING_SEC", "21600")) or core.cleanup_pending():
                            core.housekeeping()
                            space.last_housekeeping = time.monotonic()
                        await core.ADAPTERS["max"].cleanup_stale_buttons()
                    except Exception:
                        core.log.exception("ошибка обслуживания пространства %s", space.id)
            await asyncio.sleep(30)


async def close_space(space):
    space.db.close()
    for adapter in space.memory["ADAPTERS"].values():
        if adapter.name == "max":
            await adapter.http.aclose()
        else:
            await adapter.bot.session.close()


async def close():
    for space in OPEN.values():
        await close_space(space)
    OPEN.clear()
