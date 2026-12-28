"""Global groups and channels list and a multi-select editor for workspace destinations."""
import secrets

import core
import resources
import spaces
from services import channels, directory, unassigned
from services import telegram_discovery as discovery

BACK = ("← Группы и каналы", "m:groups")


def catalog():
    teams = unassigned._teams()
    bound = channels.bindings(channels.live())
    chats = {key: ("", "unknown") for key in bound}
    for row in spaces.root().db.execute("SELECT * FROM directory_chats ORDER BY title,platform,address"):
        key = row["platform"], row["address"]
        if row["access"] != "left" or key in bound:
            chats[key] = row["title"], row["access"]
    return teams, bound, chats


def start(uid, sid, name=None):
    before = None
    if sid is not None:
        if sid not in unassigned._teams():
            return directory.STALE
        before = spaces.settings_values(spaces.settings_record(sid))
        name = before[0]
    elif not spaces.only_global_admins() or not name:
        return directory.STALE
    selected = [list(key) for key in channels.destinations(before)] if before else []
    return listing(uid, {"sid": sid, "name": name, "before": before, "selected": selected})


def _valid(form):
    if not form:
        return True
    sid = form["sid"]
    if sid is None:
        return spaces.only_global_admins()
    return sid in unassigned._teams() and spaces.settings_values(spaces.settings_record(sid)) == form["before"]


def _discovery(rows, lines):
    identity = discovery.bot_id()
    if not identity:
        return
    state = discovery.status()
    if state == identity:
        rows.append([("Отключить поиск Telegram", ["groups", "disable", identity])])
    else:
        if state in ("webhook", "conflict"):
            lines.append("Поиск Telegram остановлен. Проверьте webhook, токен и другие подключения.")
        rows.append([("Включить поиск Telegram", ["groups", "enable", identity])])


def listing(uid, form=None, number=0, notice=""):
    if not _valid(form):
        return directory.STALE
    teams, bound, chats = catalog()
    items, nav = directory.page(list(chats), number, ["groups", "page", form])
    if form:
        lines = [f"📢 {form['name']} · выбрано {len(form['selected'])}",
                 "Отметьте группы. Посты уйдут во все отмеченные после сохранения и одобрения поста."]
    else:
        lines = [f"📢 Группы и каналы · {len(chats)}", "Нажмите «Обновить права» для проверки этой страницы."]
    if notice:
        lines.append(notice)
    if not chats:
        lines.append("Пока пусто. Добавьте бота в группу или укажите ID в настройках пространства.")
    rows: list = []
    for key in items:
        platform, address = key
        title, access = chats[key]
        targets = ", ".join(f"№{sid} {teams.get(sid, '')}" for sid in bound.get(key, []))
        label = f"{channels.PLATFORM[platform]} · {title[:50] or address}"
        description = f"{label} · {address}" if title else label
        lines.append(f"{description}\n{channels.ACCESS[access]} · {targets[:106] or 'Без пространства'}")
        if form:
            mark = "☑️" if list(key) in form["selected"] else "⬜"
            rows.append([(f"{mark} {label[:45]}", ["groups", "toggle", form, number, list(key)])])
    rows.extend(nav)
    if items:
        rows.append([("🔄 Обновить права", ["groups", "refresh", form, number, items])])
    if form:
        rows.append([("Далее · проверить выбор", ["groups", "preview", form])])
        rows.append([("Отмена", "m:groups" if form["sid"] is None else f"m:space:{form['sid']}")])
    else:
        if teams:
            rows.append([("➕ Выбрать пространство", ["groups", "teams"])])
        if spaces.only_global_admins():
            rows.append([("Создать пространство", "m:groups:new")])
        _discovery(rows, lines)
        rows.append([directory.BACK])
    return directory.screen(uid, "\n\n".join(lines), rows)


def _values(form):
    fields = [",".join(a for p, a in form["selected"] if p == platform) for platform in channels.PLATFORM]
    before = form["before"]
    return spaces._normalized_settings([form["name"], before[1] if before else None, *fields], form["sid"], before)


def preview(uid, form):
    try:
        values = _values(form)
    except ValueError as exc:
        return listing(uid, form, notice=core.err(exc))
    if values == form["before"]:
        return listing(uid, form, notice="Выбор не изменился.")
    chats = catalog()[2]
    lines = [f"Сохранить группы для «{form['name']}»?", "Посты будут направляться во все группы ниже."]
    for key in form["selected"]:
        platform, address = key
        title = chats.get(tuple(key), ("", ""))[0]
        lines.append(f"{channels.PLATFORM[platform]} · {title[:48]} · {address}")
    return directory.screen(uid, "\n".join(lines), [[("✅ Сохранить", ["groups", "apply", form])],
                                                     [("← Изменить выбор", ["groups", "page", form, 0])]])


async def apply(adapter, uid, form):
    before, sid = form["before"], form["sid"]
    old = set(channels.destinations(before)) if before else set()
    added = [tuple(key) for key in form["selected"] if tuple(key) not in old]
    async with resources.slot("channel_check", 1):
        checked = await channels.inspect(adapter, added, channels.bindings(channels.live()))
    if not core.is_global_admin(adapter, uid) or not _valid(form) or spaces.update_in_progress():
        return directory.STALE
    for key, check in checked.items():
        if check.access != "admin" or check.chat_id is None:
            return listing(uid, form, notice=f"Не сохранено. Нужны права администратора и публикации.\n{check.report[:300]}")
        if key[0] == "tg" and key[1].startswith("@"):
            form["selected"][form["selected"].index(list(key))][1] = str(check.chat_id)
        elif key[1] != str(check.chat_id):
            return directory.STALE
    try:
        values = _values(form)
        if sid is None:
            return spaces.created_card(spaces.create_record(values).id)
    except ValueError as exc:
        return listing(uid, form, notice=core.err(exc))
    # Same conflict, publication and provisioning guards as the manual edit form.
    payload = f"m:space_save:{sid}:{secrets.token_urlsafe(12)}"
    spaces.settings_state()[("max", uid)] = {"sid": sid, "before": before, "values": values, "payload": payload}
    return await spaces.settings_save(adapter, uid, payload)


async def menu(adapter, uid, act="page", *args):
    if act == "new":
        return directory.prompt(adapter, uid, "new")
    if act == "start":
        return start(uid, args[0])
    if act == "teams":
        if len(args) < 2:
            return directory.teams(uid, "Выберите пространство для настройки групп.", unassigned._teams(),
                                   ["groups", act], args[0] if args else 0, BACK)
        return start(uid, args[1])
    if act in ("enable", "confirm", "disable"):
        identity = discovery.bot_id()
        if not identity or identity != args[0]:
            return directory.STALE
        if act == "enable":
            return directory.screen(uid, "Включить получение событий о правах бота в Telegram?\n"
                                    "Включайте, только если этот токен не используется другим получателем обновлений. "
                                    "Бот будет подтверждать очередь Telegram, включая старые события. "
                                    "Действующий webhook не отключается.",
                                    [[("Включить", ["groups", "confirm", identity])], [BACK]])
        discovery.configure(identity if act == "confirm" else "")
        return listing(uid)
    if act == "page":
        if not args:
            _, bound, chats = catalog()
            unknown = [key for key in list(chats)[:directory.SIZE] if chats[key][1] == "unknown"]
            if unknown:
                async with resources.slot("channel_check", 1):
                    await channels.inspect(adapter, unknown, bound)
                if not core.is_global_admin(adapter, uid):
                    return directory.STALE
        return listing(uid, *args)
    form, *rest = args
    if not _valid(form):
        return directory.STALE
    if act == "toggle":
        number, key = rest
        selected = form["selected"]
        if key in selected:
            selected.remove(key)
        elif sum(k[0] == key[0] for k in selected) >= 8:
            return listing(uid, form, number, "Не больше 8 групп одной платформы.")
        else:
            selected.append(key)
        return listing(uid, form, number)
    if act == "refresh":
        number, items = rest
        async with resources.slot("channel_check", 1):
            await channels.inspect(adapter, map(tuple, items), channels.bindings(channels.live()))
        if not core.is_global_admin(adapter, uid):
            return directory.STALE
        return listing(uid, form, number, "Проверка завершена.")
    if act == "preview":
        return preview(uid, form)
    if act == "apply":
        return await apply(adapter, uid, form)
    return directory.STALE
